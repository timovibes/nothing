"""
PR 1.3: the status machine, compare-and-set status changes, and the locks that stop two
requests racing on the same intent, fraud case, wallet or payout. The four races from the
review are in test_known_bugs.py; these cover the building blocks and the remaining paths.
"""

import pytest

from app.core.database import SessionLocal
from app.core.unit_of_work import unit_of_work
from app.models.fraud import FraudCase, FraudCaseStatus
from app.models.ledger import LedgerEntry
from app.models.payment import PaymentIntent, PaymentIntentStatus
from app.models.settlement import Payout, PayoutStatus
from app.models.webhook import WebhookEvent
from app.repositories.payment_repository import PaymentRepository
from app.repositories.settlement_repository import SettlementRepository
from app.services.ledger_service import LedgerService
from app.services.payment_state import PaymentIntentStateError, PaymentIntentStateMachine
from app.services.processor_adapter import SandboxProcessorAdapter
from app.services.settlement_service import SettlementService
from tests.support import assert_money_invariants, create_intent, new_client, pay, run_concurrently, session, slow_down

Status = PaymentIntentStatus


def _intent(intent_id) -> PaymentIntent:
    db = SessionLocal()
    try:
        return db.get(PaymentIntent, intent_id)
    finally:
        db.close()


def _held_for_review(api, merchant, admin_headers) -> tuple[dict, str]:
    held = pay(api, merchant.key("sk_test"), 2_000_000)  # high value + guest checkout = manual review
    case_id = api.get("/api/v1/fraud/cases/pending", headers=admin_headers).json()[0]["id"]
    return held, case_id


# ---------- the status machine ----------

@pytest.mark.parametrize("final", [Status.SUCCEEDED, Status.DECLINED, Status.CANCELED])
def test_a_finished_intent_can_never_change_status(final):
    for wanted in Status:
        assert not PaymentIntentStateMachine.can_move(final, wanted)


@pytest.mark.parametrize(
    "current, wanted",
    [
        (Status.REQUIRES_PAYMENT_METHOD, Status.SUCCEEDED),  # skipping the processor
        (Status.PROCESSING, Status.REQUIRES_PAYMENT_METHOD),  # un-claiming a possibly charged intent
    ],
)
def test_shortcuts_through_the_lifecycle_are_refused(current, wanted):
    with pytest.raises(PaymentIntentStateError):
        PaymentIntentStateMachine.check(None, current, wanted)


def test_a_status_change_based_on_a_stale_read_is_refused(api, merchant):
    intent_id = create_intent(api, merchant.key("sk_test"), 500_000).json()["id"]
    first, second = SessionLocal(), SessionLocal()
    try:
        # Both sessions read the intent while it awaits a payment method
        mine = first.get(PaymentIntent, intent_id)
        theirs = second.get(PaymentIntent, intent_id)
        assert mine.status == theirs.status == Status.REQUIRES_PAYMENT_METHOD

        with unit_of_work(first):
            PaymentRepository(first).transition(mine, Status.DECLINED, failure_reason="card_blacklisted")

        with pytest.raises(PaymentIntentStateError):
            with unit_of_work(second):
                PaymentRepository(second).transition(theirs, Status.PROCESSING)
    finally:
        first.close()
        second.close()
    assert _intent(intent_id).status == Status.DECLINED


def test_confirming_a_finished_intent_is_a_400_not_a_crash(api, merchant):
    headers = merchant.key("sk_test")
    paid = pay(api, headers, 500_000)
    card = api.post("/api/v1/payments/payment-methods", json={
        "card_number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvv": "123",
    }, headers=headers).json()["id"]
    response = api.post(f"/api/v1/payments/payment-intents/{paid['id']}/confirm",
                        json={"payment_method_id": card}, headers=headers)
    assert response.status_code == 400


# ---------- the processor ----------

def test_the_sandbox_processor_charges_once_per_idempotency_key():
    adapter = SandboxProcessorAdapter()
    first = adapter.authorize(500_000, "KES", "tok_x", idempotency_key="pi_test:1")
    again = adapter.authorize(500_000, "KES", "tok_x", idempotency_key="pi_test:1")
    other = adapter.authorize(500_000, "KES", "tok_x", idempotency_key="pi_test:2")
    assert again is first
    assert other.processor_reference != first.processor_reference


# ---------- fraud review ----------

def test_a_rejected_case_declines_the_payment_and_cannot_be_decided_again(api, merchant, admin_headers):
    held, case_id = _held_for_review(api, merchant, admin_headers)
    decide = f"/api/v1/fraud/cases/{case_id}/decide"

    rejected = api.post(decide, json={"approved": False}, headers=admin_headers)
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    assert _intent(held["id"]).status == Status.DECLINED

    assert api.post(decide, json={"approved": True}, headers=admin_headers).status_code == 409
    assert _intent(held["id"]).status == Status.DECLINED
    assert_money_invariants()


def test_retrying_a_failed_approval_does_not_charge_the_card_again(api, merchant, admin_headers, monkeypatch):
    held, case_id = _held_for_review(api, merchant, admin_headers)
    decide = f"/api/v1/fraud/cases/{case_id}/decide"

    charges = []
    original_decide = SandboxProcessorAdapter._decide

    def counting_decide(self, amount_minor):
        charges.append(amount_minor)
        return original_decide(self, amount_minor)

    monkeypatch.setattr(SandboxProcessorAdapter, "_decide", counting_decide)

    def crash(*args, **kwargs):
        raise RuntimeError("injected crash")

    with monkeypatch.context() as patch:
        patch.setattr(LedgerService, "record_successful_payment", crash)
        assert new_client(raise_server_exceptions=False).post(
            decide, json={"approved": True}, headers=admin_headers
        ).status_code == 500

    assert api.post(decide, json={"approved": True}, headers=admin_headers).status_code == 200
    assert _intent(held["id"]).status == Status.SUCCEEDED
    assert charges == [2_000_000], f"the card was charged {len(charges)} times"
    assert_money_invariants()


def test_parallel_decisions_on_one_case_apply_once(merchant, admin_headers):
    api = new_client()
    held, case_id = _held_for_review(api, merchant, admin_headers)

    def decide(approved):
        return lambda: new_client(raise_server_exceptions=False).post(
            f"/api/v1/fraud/cases/{case_id}/decide", json={"approved": approved}, headers=admin_headers
        )

    codes = sorted(r.status_code for r in run_concurrently(decide(True), decide(False)))

    assert codes == [200, 409], codes
    db = SessionLocal()
    try:
        case = db.get(FraudCase, case_id)
        intent = db.get(PaymentIntent, held["id"])
        # Whichever won, the case and the payment agree
        assert (case.status, intent.status) in {
            (FraudCaseStatus.APPROVED, Status.SUCCEEDED),
            (FraudCaseStatus.REJECTED, Status.DECLINED),
        }
    finally:
        db.close()
    assert_money_invariants()


# ---------- payouts ----------

def test_two_workers_paying_the_same_payout_pay_it_once(live_merchant, mailbox, monkeypatch):
    pay(new_client(), live_merchant.key("sk_live"), 500_000)
    with session() as db:
        SettlementService(db).sweep_all_merchant_balances()
    # Both workers list the payout as due before either has marked it paid
    slow_down(monkeypatch, SettlementRepository, "get_due_in_transit_payouts")

    def worker():
        with session() as db:
            return SettlementService(db).process_due_payouts(ignore_date_check=True)

    paid = run_concurrently(worker, worker)

    assert sorted(len(ids) for ids in paid) == [0, 1], f"both workers paid it: {paid}"
    with session() as db:
        payout = db.query(Payout).one()
        assert payout.status == PayoutStatus.PAID
        # Sent and paid, two legs each: a second "paid" posting would take the money out of our cash twice
        assert db.query(LedgerEntry).filter(LedgerEntry.reference_id == payout.id).count() == 4
        assert db.query(WebhookEvent).filter(WebhookEvent.event_type == "payout.paid").count() == 1
    assert [subject for subject in mailbox.subjects() if subject.startswith("Payout sent")] == ["Payout sent: KES 4,825.00"]
    assert_money_invariants()
