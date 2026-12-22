"""
PR 1.1: every money operation is one transaction. A failure anywhere in it leaves nothing
behind, and emails only go out once the change they describe is committed.

The integration tests inject a crash late in each operation, after the ledger and wallet
have been written, so there is something to roll back.
"""

import logging

import pytest
from sqlalchemy import event

from app.core.database import SessionLocal
from app.core.unit_of_work import after_commit, unit_of_work
from app.models.fraud import FraudCase, FraudCaseStatus, RiskAssessment
from app.models.ledger import LedgerEntry, LedgerEntryType, WalletBalance
from app.models.notification import Notification, NotificationStatus
from app.models.payment import PaymentIntent, PaymentIntentStatus
from app.models.refund import Refund
from app.models.settlement import Payout
from app.models.webhook import WebhookEvent
from app.repositories.settlement_repository import SettlementRepository
from app.services.ledger_service import LedgerService
from app.services.settlement_service import SettlementService
from app.services.webhook_service import WebhookService
from tests.support import (
    assert_money_invariants,
    confirm,
    create_intent,
    create_merchant,
    new_client,
    pay,
    refund,
    tokenize,
)


def _count(model, *filters) -> int:
    db = SessionLocal()
    try:
        return db.query(model).filter(*filters).count()
    finally:
        db.close()


def _wallet_balance(merchant_id) -> int:
    db = SessionLocal()
    try:
        wallet = db.query(WalletBalance).filter(WalletBalance.merchant_id == merchant_id).one_or_none()
        return 0 if wallet is None else wallet.available_balance_minor
    finally:
        db.close()


def _intent(intent_id) -> PaymentIntent:
    db = SessionLocal()
    try:
        return db.get(PaymentIntent, intent_id)
    finally:
        db.close()


def _empty_wallet(merchant) -> WalletBalance:
    return WalletBalance(merchant_id=merchant.id, currency="USD", livemode=False, available_balance_minor=0, total_settled_minor=0)


def _crash(*args, **kwargs):
    raise RuntimeError("injected crash")


# ---------- the helper ----------

def test_nested_units_of_work_commit_once_at_the_outermost(merchant):
    db = SessionLocal()
    commits = []
    event.listen(db, "after_commit", lambda session: commits.append(1))
    try:
        with unit_of_work(db):
            with unit_of_work(db):
                db.add(_empty_wallet(merchant))
            assert commits == [], "the inner unit of work committed on its own"
        assert commits == [1]
    finally:
        db.close()
    assert _count(WalletBalance, WalletBalance.currency == "USD") == 1


def test_a_failure_in_the_outer_unit_of_work_discards_the_inner_writes(merchant):
    db = SessionLocal()
    try:
        with pytest.raises(RuntimeError, match="injected crash"):
            with unit_of_work(db):
                with unit_of_work(db):
                    db.add(_empty_wallet(merchant))
                _crash()
    finally:
        db.close()
    assert _count(WalletBalance, WalletBalance.currency == "USD") == 0


def test_a_commit_inside_a_unit_of_work_is_refused(merchant):
    db = SessionLocal()
    try:
        with pytest.raises(RuntimeError, match="inside unit_of_work"):
            with unit_of_work(db):
                db.add(_empty_wallet(merchant))
                db.commit()
    finally:
        db.close()
    assert _count(WalletBalance, WalletBalance.currency == "USD") == 0


def test_after_commit_runs_once_the_data_is_visible_and_never_on_rollback(merchant):
    db = SessionLocal()
    seen_on_commit, seen_on_rollback = [], []
    try:
        with unit_of_work(db):
            db.add(_empty_wallet(merchant))
            after_commit(db, lambda: seen_on_commit.append(_count(WalletBalance, WalletBalance.currency == "USD")))

        with pytest.raises(RuntimeError):
            with unit_of_work(db):
                after_commit(db, lambda: seen_on_rollback.append(1))
                _crash()
    finally:
        db.close()
    assert seen_on_commit == [1], "the callback ran before the row was committed"
    assert seen_on_rollback == []


def test_a_failing_after_commit_callback_is_logged_not_raised(merchant, caplog):
    db = SessionLocal()
    try:
        with caplog.at_level(logging.ERROR, logger="app.core.unit_of_work"):
            with unit_of_work(db):
                db.add(_empty_wallet(merchant))
                after_commit(db, _crash)
    finally:
        db.close()
    assert _count(WalletBalance, WalletBalance.currency == "USD") == 1
    assert "after-commit callback" in caplog.text


def test_ledger_posting_outside_a_unit_of_work_is_refused(merchant):
    db = SessionLocal()
    try:
        with pytest.raises(RuntimeError, match="unit_of_work"):
            LedgerService(db).record_successful_payment(merchant.id, merchant.id, 500_000, "KES", 17_500, livemode=False)
    finally:
        db.close()


# ---------- the money paths ----------

def test_crash_while_recording_a_charge_rolls_back_everything_after_the_claim(api, merchant, mailbox, monkeypatch):
    # Since PR 1.3 a confirm commits in steps: claim (intent -> processing, risk assessment),
    # then the processor call, then the result. A crash in the last step rolls back that step
    # whole: no status change, ledger posting, wallet credit, webhook or email. The intent
    # stays processing, because the card may already be charged: confirming it again must be
    # refused, not charge twice. Phase 2's recovery job finishes such intents.
    headers = merchant.key("sk_test")
    intent_id = create_intent(api, headers, 500_000).json()["id"]
    payment_method_id = tokenize(api, headers)

    with monkeypatch.context() as patch:
        # Runs after the intent is marked succeeded, the ledger posted and the wallet credited
        patch.setattr(WebhookService, "emit_event", _crash)
        crashed = confirm(new_client(raise_server_exceptions=False), headers, intent_id, payment_method_id)

    assert crashed.status_code == 500
    intent = _intent(intent_id)
    assert intent.status == PaymentIntentStatus.PROCESSING
    assert _count(RiskAssessment) == 1  # committed with the claim
    assert _count(LedgerEntry) == 0
    assert _count(WebhookEvent) == 0
    assert _count(Notification) == 0
    assert _wallet_balance(merchant.id) == 0
    assert mailbox.sent == [], "a receipt went out for a payment whose result was rolled back"
    assert_money_invariants()

    assert confirm(api, headers, intent_id, payment_method_id).status_code == 400
    assert_money_invariants()


def test_receipt_email_goes_out_only_after_the_payment_is_committed(api, merchant, mailbox, monkeypatch):
    statuses_when_sent = []
    original_send = mailbox.send

    def spy(to_email, subject, body):
        db = SessionLocal()  # a separate connection only sees committed data
        try:
            statuses_when_sent.append([intent.status for intent in db.query(PaymentIntent)])
        finally:
            db.close()
        return original_send(to_email, subject, body)

    monkeypatch.setattr(mailbox, "send", spy)
    pay(api, merchant.key("sk_test"), 500_000)

    assert statuses_when_sent == [[PaymentIntentStatus.SUCCEEDED]]
    assert any(subject.startswith("Payment received") for subject in mailbox.subjects())
    assert _count(Notification, Notification.status == NotificationStatus.SENT) == 1


def test_crash_during_a_refund_leaves_no_refund_behind(api, merchant, mailbox, monkeypatch):
    headers = merchant.key("sk_test")
    paid = pay(api, headers, 500_000)
    balance_before = _wallet_balance(merchant.id)
    emails_before = len(mailbox.sent)

    with monkeypatch.context() as patch:
        patch.setattr(WebhookService, "emit_event", _crash)
        crashed = refund(new_client(raise_server_exceptions=False), headers, paid["id"], 100_000)

    assert crashed.status_code == 500
    assert _count(Refund) == 0
    assert _count(LedgerEntry, LedgerEntry.entry_type == LedgerEntryType.REFUND) == 0
    assert _wallet_balance(merchant.id) == balance_before
    assert len(mailbox.sent) == emails_before
    assert_money_invariants()

    assert refund(api, headers, paid["id"], 100_000).status_code == 201
    assert_money_invariants()


def test_a_fraud_approval_that_fails_leaves_the_case_pending(api, merchant, admin_headers, monkeypatch):
    headers = merchant.key("sk_test")
    held = pay(api, headers, 2_000_000)  # high value + guest checkout = manual review
    case_id = api.get("/api/v1/fraud/cases/pending", headers=admin_headers).json()[0]["id"]
    decide = f"/api/v1/fraud/cases/{case_id}/decide"

    with monkeypatch.context() as patch:
        patch.setattr(LedgerService, "record_successful_payment", _crash)
        crashed = new_client(raise_server_exceptions=False).post(decide, json={"approved": True}, headers=admin_headers)

    assert crashed.status_code == 500
    assert _count(FraudCase, FraudCase.status == FraudCaseStatus.PENDING) == 1
    assert _intent(held["id"]).status == PaymentIntentStatus.PROCESSING
    assert_money_invariants()

    assert api.post(decide, json={"approved": True}, headers=admin_headers).status_code == 200
    assert _intent(held["id"]).status == PaymentIntentStatus.SUCCEEDED
    assert_money_invariants()


def test_one_merchant_failing_in_a_sweep_does_not_undo_another(api, monkeypatch):
    first, second = create_merchant(live=True), create_merchant(live=True)
    for each in (first, second):
        pay(api, each.key("sk_live"), 500_000)

    original_list = SettlementRepository.get_wallets_due_for_payout
    original_create = SettlementRepository.create_payout

    def first_merchant_first(self):
        return sorted(original_list(self), key=lambda wallet: wallet.merchant_id == second.id)

    def fail_for_second(self, merchant_id, *args, **kwargs):
        if merchant_id == second.id:
            _crash()
        return original_create(self, merchant_id, *args, **kwargs)

    monkeypatch.setattr(SettlementRepository, "get_wallets_due_for_payout", first_merchant_first)
    monkeypatch.setattr(SettlementRepository, "create_payout", fail_for_second)

    db = SessionLocal()
    try:
        with pytest.raises(RuntimeError, match="injected crash"):
            SettlementService(db).sweep_all_merchant_balances()
    finally:
        db.close()

    assert _count(Payout, Payout.merchant_id == first.id) == 1
    assert _wallet_balance(first.id) == 0
    assert _count(Payout, Payout.merchant_id == second.id) == 0
    assert _wallet_balance(second.id) == 482_500
    assert _count(LedgerEntry, LedgerEntry.merchant_id == second.id, LedgerEntry.entry_type == LedgerEntryType.PAYOUT) == 0
    assert_money_invariants()
