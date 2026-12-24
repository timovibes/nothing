"""
Baseline behaviour that works today and must keep working through the Phase 1 refactors:
the happy paths, the sandbox decline rules, key/secret checks, refunds, payouts and the
manual fraud review flow.
"""

import pytest

from app.core.database import SessionLocal
from app.models.ledger import LedgerAccountType, LedgerEntry, WalletBalance
from app.models.payment import PaymentIntent
from app.models.settlement import Payout, PayoutStatus
from app.models.webhook import WebhookEvent
from app.services.settlement_service import SettlementService
from tests.support import (
    TEST_CARD,
    assert_money_invariants,
    confirm,
    create_intent,
    create_merchant,
    pay,
    refund,
    tokenize,
)


def _wallet_balance(merchant_id) -> int:
    db = SessionLocal()
    try:
        wallet = db.query(WalletBalance).filter(WalletBalance.merchant_id == merchant_id).one()
        return wallet.available_balance_minor
    finally:
        db.close()


# ---------- payments ----------

def test_approved_payment_posts_balanced_ledger_and_credits_wallet(api, merchant, mailbox):
    intent = pay(api, merchant.key("sk_test"), 500_000)

    assert intent["status"] == "succeeded"
    assert intent["failure_reason"] is None

    db = SessionLocal()
    try:
        legs = {e.account_type: e.amount_minor for e in db.query(LedgerEntry).all()}
        events = [e.event_type for e in db.query(WebhookEvent).all()]
    finally:
        db.close()
    # 2.9% of 500,000 = 14,500, plus the 3,000 flat fee
    assert legs == {
        LedgerAccountType.PROCESSOR_RECEIVABLE: 500_000,
        LedgerAccountType.MERCHANT_PAYABLE: 482_500,
        LedgerAccountType.PLATFORM_REVENUE: 17_500,
    }
    assert _wallet_balance(merchant.id) == 482_500
    assert events == ["payment_intent.succeeded"]
    assert any(subject.startswith("Payment received") for subject in mailbox.subjects())
    assert_money_invariants()


@pytest.mark.parametrize(
    "amount_minor, status, failure_reason",
    [
        (500_001, "declined", "insufficient_funds"),
        (500_002, "declined", "card_blocked"),
        (500_003, "processing", "processor_timeout"),
    ],
)
def test_sandbox_amount_rules(api, merchant, amount_minor, status, failure_reason):
    intent = pay(api, merchant.key("sk_test"), amount_minor)

    assert intent["status"] == status
    assert intent["failure_reason"] == failure_reason
    assert_money_invariants()  # includes: no ledger posting for anything that didn't succeed


def test_create_intent_is_idempotent_by_key(api, merchant):
    first = create_intent(api, merchant.key("sk_test"), 5_000, idempotency_key="order-1234")
    second = create_intent(api, merchant.key("sk_test"), 5_000, idempotency_key="order-1234")

    assert first.status_code == second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    db = SessionLocal()
    try:
        assert db.query(PaymentIntent).count() == 1
    finally:
        db.close()


def test_confirming_a_finished_intent_again_is_rejected(api, merchant):
    headers = merchant.key("sk_test")
    intent = pay(api, headers, 500_000)

    again = confirm(api, headers, intent["id"], tokenize(api, headers))

    assert again.status_code == 400
    assert_money_invariants()


def test_merchant_cannot_see_another_merchants_intent(api, merchant):
    other = create_merchant()
    intent = create_intent(api, merchant.key("sk_test"), 5_000).json()

    response = api.get(f"/api/v1/payments/payment-intents/{intent['id']}", headers=other.key("sk_test"))

    assert response.status_code == 404


# ---------- browser checkout: publishable key + client_secret ----------

def test_checkout_flow_requires_the_intents_client_secret(api, merchant):
    intent = create_intent(api, merchant.key("sk_test"), 500_000).json()
    pk = merchant.key("pk_test")
    base = f"/api/v1/checkout/payment-intents/{intent['id']}"

    assert api.get(base, params={"client_secret": "pi_secret_wrong"}, headers=pk).status_code == 404
    shown = api.get(base, params={"client_secret": intent["client_secret"]}, headers=pk)
    assert shown.status_code == 200
    assert shown.json()["amount_minor"] == 500_000
    assert "client_secret" not in shown.json()

    payment_method = api.post("/api/v1/checkout/payment-methods", json=TEST_CARD, headers=pk)
    assert payment_method.status_code == 201
    body = {"payment_method_id": payment_method.json()["id"]}

    wrong = api.post(f"{base}/confirm", params={"client_secret": "pi_secret_wrong"}, json=body, headers=pk)
    assert wrong.status_code == 404
    right = api.post(f"{base}/confirm", params={"client_secret": intent["client_secret"]}, json=body, headers=pk)
    assert right.status_code == 200
    assert right.json()["status"] == "succeeded"
    assert_money_invariants()


def test_each_route_family_only_accepts_its_own_key_type(api, merchant):
    publishable_on_server_route = create_intent(api, merchant.key("pk_test"), 5_000)
    secret_on_browser_route = api.post("/api/v1/checkout/payment-methods", json=TEST_CARD, headers=merchant.key("sk_test"))
    unknown_key = create_intent(api, {"Authorization": "Bearer sk_test_not-a-real-key"}, 5_000)

    assert publishable_on_server_route.status_code == 401
    assert secret_on_browser_route.status_code == 401
    assert unknown_key.status_code == 401


# ---------- refunds ----------

def test_partial_then_full_refund(api, merchant):
    headers = merchant.key("sk_test")
    intent = pay(api, headers, 500_000)

    partial = refund(api, headers, intent["id"], 200_000)
    rest = refund(api, headers, intent["id"])  # no amount: refund whatever is left
    nothing_left = refund(api, headers, intent["id"])

    assert partial.status_code == 201 and partial.json()["amount_minor"] == 200_000
    assert rest.status_code == 201 and rest.json()["amount_minor"] == 300_000
    assert nothing_left.status_code == 400
    # The platform keeps its 17,500 fee, so a fully refunded merchant ends up owing it
    assert _wallet_balance(merchant.id) == -17_500
    assert_money_invariants()


def test_refund_larger_than_payment_is_rejected(api, merchant):
    headers = merchant.key("sk_test")
    intent = pay(api, headers, 500_000)

    response = refund(api, headers, intent["id"], 500_001)

    assert response.status_code == 400
    assert_money_invariants()


def test_only_succeeded_payments_can_be_refunded(api, merchant):
    headers = merchant.key("sk_test")
    declined = pay(api, headers, 500_001)

    assert refund(api, headers, declined["id"]).status_code == 400


# ---------- payouts ----------

def test_sweep_moves_live_balance_into_a_payout_that_gets_paid(api, live_merchant):
    pay(api, live_merchant.key("sk_live"), 500_000)

    db = SessionLocal()
    try:
        swept = SettlementService(db).sweep_all_merchant_balances()
        paid_ids = SettlementService(db).process_due_payouts(ignore_date_check=True)
        payouts = db.query(Payout).all()
    finally:
        db.close()

    assert len(swept) == 1
    assert [(p.amount_minor, p.status) for p in payouts] == [(482_500, PayoutStatus.PAID)]
    assert paid_ids == [payouts[0].id]
    assert _wallet_balance(live_merchant.id) == 0
    assert_money_invariants()


# ---------- fraud review ----------

def test_high_risk_payment_is_held_until_an_admin_approves_it(api, merchant, admin_headers):
    headers = merchant.key("sk_test")
    # 2,000,000 is "high value" (+30) and there is no customer on file (+20): score 50 = manual review
    held = pay(api, headers, 2_000_000)
    assert held["status"] == "processing"
    assert_money_invariants()  # nothing posted while held

    cases = api.get("/api/v1/fraud/cases/pending", headers=admin_headers).json()
    assert [case["payment_intent_id"] for case in cases] == [held["id"]]

    decision = api.post(f"/api/v1/fraud/cases/{cases[0]['id']}/decide", json={"approved": True}, headers=admin_headers)
    assert decision.status_code == 200

    after = api.get(f"/api/v1/payments/payment-intents/{held['id']}", headers=headers).json()
    assert after["status"] == "succeeded"
    assert_money_invariants()


def test_fraud_review_queue_is_admin_only(api, merchant):
    assert api.get("/api/v1/fraud/cases/pending", headers=merchant.key("sk_test")).status_code == 401
