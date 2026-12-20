"""
One test per money bug found in the review. Each is marked known_bug: expected to fail
today with an AssertionError. When the planned fix lands, the test passes, strict xfail
turns that into a failure, and the fix's PR deletes the marker. The suite is the
scorecard for Phase 1.

The concurrency tests hold the race window open with slow_down() so they reproduce on
every run, not just occasionally.
"""

import threading

from app.core.database import SessionLocal
from app.models.payment import PaymentIntent
from app.models.settlement import Payout
from app.repositories.payment_repository import PaymentRepository
from app.repositories.refund_repository import RefundRepository
from app.repositories.settlement_repository import SettlementRepository
from app.services.fraud_service import FraudService
from app.services.processor_adapter import SandboxProcessorAdapter
from app.services.settlement_service import SettlementService
from tests.support import (
    assert_money_invariants,
    confirm,
    create_intent,
    known_bug,
    new_client,
    pay,
    refund,
    run_concurrently,
    slow_down,
    tokenize,
)


@known_bug("PR 1.5", "an amount smaller than the fee is accepted, then the confirm fails with a server error")
def test_payment_too_small_for_the_fee_is_rejected_cleanly(merchant):
    # Fee is 2.9% + 3,000 flat, so anything under ~3,091 minor units costs more than it brings in.
    # Since PR 1.1 the failed confirm rolls back completely (checked first, so it can't regress
    # while this stays a known bug); the customer still gets a 500. Rejecting the amount when the
    # intent is created, or the confirm with a 4xx, is a correct fix.
    client = new_client(raise_server_exceptions=False)
    headers = merchant.key("sk_test")

    created = create_intent(client, headers, 1_000)  # KES 10.00
    confirmed = None
    if created.status_code == 201:
        confirmed = confirm(client, headers, created.json()["id"], tokenize(client, headers))

    assert_money_invariants()
    assert confirmed is None or confirmed.status_code != 500, "customer got a server error while confirming"


@known_bug("PR 1.3", "two confirms of one intent both pass the status check, so the card is charged twice")
def test_parallel_confirms_charge_the_card_once(merchant, monkeypatch):
    headers = merchant.key("sk_test")
    setup = new_client()
    intent_id = create_intent(setup, headers, 500_000).json()["id"]
    payment_method_id = tokenize(setup, headers)

    authorize_calls = []
    original_authorize = SandboxProcessorAdapter.authorize

    def counting_authorize(self, *args, **kwargs):
        authorize_calls.append(1)
        return original_authorize(self, *args, **kwargs)

    monkeypatch.setattr(SandboxProcessorAdapter, "authorize", counting_authorize)
    # Hold the window between "status is requires_payment_method" and "status set to processing"
    slow_down(monkeypatch, FraudService, "check_blacklists")

    def attempt():
        return confirm(new_client(raise_server_exceptions=False), headers, intent_id, payment_method_id)

    responses = run_concurrently(attempt, attempt)

    codes = sorted(r.status_code for r in responses)
    assert len(authorize_calls) == 1, f"processor authorized the same intent {len(authorize_calls)} times"
    assert codes[0] == 200 and 400 <= codes[1] < 500, f"expected one success and one rejection, got {codes}"
    assert_money_invariants()


@known_bug("PR 1.3", "two refunds read the refunded total before either commits, so together they over-refund")
def test_parallel_refunds_cannot_exceed_the_payment(merchant, monkeypatch):
    headers = merchant.key("sk_test")
    intent = pay(new_client(), headers, 500_000)
    slow_down(monkeypatch, RefundRepository, "get_total_refunded")

    def attempt():
        return refund(new_client(raise_server_exceptions=False), headers, intent["id"], 300_000)

    responses = run_concurrently(attempt, attempt)

    codes = sorted(r.status_code for r in responses)
    assert codes == [201, 400], f"two refunds of 300,000 against 500,000: expected [201, 400], got {codes}"
    assert_money_invariants()


@known_bug("PR 1.3", "the sweep writes back a wallet balance it read earlier, wiping a payment credited meanwhile")
def test_payment_credited_during_a_payout_sweep_is_not_lost(live_merchant, monkeypatch):
    headers = live_merchant.key("sk_live")
    setup = new_client()
    pay(setup, headers, 500_000)
    second_intent_id = create_intent(setup, headers, 100_000).json()["id"]
    second_payment_method_id = tokenize(setup, headers)

    # After the sweep has read the wallet but before it writes it back, let another payment land.
    landed = {}
    original_create_payout = SettlementRepository.create_payout

    def create_payout_then_let_a_payment_land(self, *args, **kwargs):
        payout = original_create_payout(self, *args, **kwargs)
        if "thread" not in landed:
            def second_payment():
                landed["response"] = confirm(new_client(), headers, second_intent_id, second_payment_method_id)

            landed["thread"] = threading.Thread(target=second_payment, daemon=True)
            landed["thread"].start()
            # A fixed version may lock the wallet, making the payment wait for the sweep instead:
            # don't wait forever here, or the test would deadlock against a correct fix.
            landed["thread"].join(timeout=3)
        return payout

    monkeypatch.setattr(SettlementRepository, "create_payout", create_payout_then_let_a_payment_land)

    db = SessionLocal()
    try:
        SettlementService(db).sweep_all_merchant_balances()
    finally:
        db.close()
    landed["thread"].join(timeout=10)

    assert landed["response"].status_code == 200 and landed["response"].json()["status"] == "succeeded"
    assert_money_invariants()


@known_bug("PR 1.3", "deciding a fraud case a second time authorizes and posts the payment again")
def test_a_fraud_case_can_only_be_decided_once(api, merchant, admin_headers):
    held = pay(api, merchant.key("sk_test"), 2_000_000)  # high value + guest checkout = manual review
    case_id = api.get("/api/v1/fraud/cases/pending", headers=admin_headers).json()[0]["id"]

    first = api.post(f"/api/v1/fraud/cases/{case_id}/decide", json={"approved": True}, headers=admin_headers)
    second = api.post(f"/api/v1/fraud/cases/{case_id}/decide", json={"approved": True}, headers=admin_headers)

    assert first.status_code == 200
    assert 400 <= second.status_code < 500, f"second decision on case for intent {held['id']} returned {second.status_code}"
    assert_money_invariants()


@known_bug("PR 1.2", "two creates with the same idempotency key race past the lookup and create two intents")
def test_parallel_creates_with_one_idempotency_key_make_one_intent(merchant, monkeypatch):
    headers = merchant.key("sk_test")
    slow_down(monkeypatch, PaymentRepository, "find_by_idempotency_key")

    def attempt():
        return create_intent(new_client(raise_server_exceptions=False), headers, 5_000, idempotency_key="order-42")

    responses = run_concurrently(attempt, attempt)

    assert all(r.status_code in (200, 201) for r in responses), [r.status_code for r in responses]
    db = SessionLocal()
    try:
        count = db.query(PaymentIntent).filter(PaymentIntent.idempotency_key == "order-42").count()
    finally:
        db.close()
    assert count == 1, f"one idempotency key produced {count} intents"
    assert responses[0].json()["id"] == responses[1].json()["id"]


@known_bug("PR 1.4", "test-mode payments credit the same wallet that real payouts are swept from")
def test_sweep_never_pays_out_test_mode_money(api, live_merchant):
    pay(api, live_merchant.key("sk_test"), 500_000)

    db = SessionLocal()
    try:
        SettlementService(db).sweep_all_merchant_balances()
        payouts = [(p.amount_minor, p.currency) for p in db.query(Payout).all()]
    finally:
        db.close()

    assert payouts == [], f"test-mode money was paid out to the merchant's bank: {payouts}"


@known_bug("PR 1.4", "only the intent records its mode, so a test key can read and refund live payments")
def test_test_key_cannot_read_or_refund_a_live_payment(api, live_merchant):
    live_intent = pay(api, live_merchant.key("sk_live"), 500_000)
    test_key = live_merchant.key("sk_test")

    read = api.get(f"/api/v1/payments/payment-intents/{live_intent['id']}", headers=test_key)
    listed = [i["id"] for i in api.get("/api/v1/payments/payment-intents", headers=test_key).json()]
    refunded = refund(api, test_key, live_intent["id"])

    assert read.status_code == 404, f"test key read a live intent (HTTP {read.status_code})"
    assert live_intent["id"] not in listed, "test key's list includes a live intent"
    assert refunded.status_code == 404, f"test key refunded a live payment (HTTP {refunded.status_code})"
