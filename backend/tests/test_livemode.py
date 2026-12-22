"""
Test and live money never mix (PR 1.4). Every money row records the mode of the API key
that created it, every read is scoped to the caller's mode, a test card can't pay a live
payment, each mode has its own wallet, and only live, KYC-approved wallets are paid out.
"""

import json
import uuid

import httpx

from app.core.database import SessionLocal
from app.models.ledger import LedgerEntry, WalletBalance
from app.models.merchant import KycStatus
from app.models.webhook import WebhookDelivery
from app.repositories.merchant_repository import MerchantRepository
from app.services.settlement_service import SettlementService
from app.services.webhook_service import WebhookService
from tests.support import (
    TEST_CARD,
    assert_money_invariants,
    confirm,
    create_intent,
    pay,
    refund,
    tokenize,
)

INTENTS = "/api/v1/payments/payment-intents"


def _wallets(merchant_id) -> dict[bool, int]:
    db = SessionLocal()
    try:
        return {
            w.livemode: w.available_balance_minor
            for w in db.query(WalletBalance).filter(WalletBalance.merchant_id == merchant_id)
        }
    finally:
        db.close()


def _sweep() -> list[dict]:
    db = SessionLocal()
    try:
        return SettlementService(db).sweep_all_merchant_balances()
    finally:
        db.close()


# ---------- every row records its mode ----------

def test_rows_created_with_a_key_carry_that_keys_mode(api, live_merchant):
    live = pay(api, live_merchant.key("sk_live"), 500_000)
    test = pay(api, live_merchant.key("sk_test"), 500_000)
    assert live["livemode"] is True and test["livemode"] is False
    assert refund(api, live_merchant.key("sk_live"), live["id"], 1_000).json()["livemode"] is True
    assert refund(api, live_merchant.key("sk_test"), test["id"], 1_000).json()["livemode"] is False

    db = SessionLocal()
    try:
        modes = {
            intent_id: {e.livemode for e in db.query(LedgerEntry).filter(LedgerEntry.reference_id == uuid.UUID(intent_id))}
            for intent_id in (live["id"], test["id"])
        }
    finally:
        db.close()
    assert modes == {live["id"]: {True}, test["id"]: {False}}
    assert_money_invariants()


# ---------- reads and writes stay in the key's mode ----------

def test_a_live_key_cannot_see_or_refund_test_payments(api, live_merchant):
    test_intent = pay(api, live_merchant.key("sk_test"), 500_000)
    live_key = live_merchant.key("sk_live")

    assert api.get(f"{INTENTS}/{test_intent['id']}", headers=live_key).status_code == 404
    assert api.get(INTENTS, headers=live_key).json() == []
    assert refund(api, live_key, test_intent["id"]).status_code == 404
    assert api.get(f"{INTENTS}/{test_intent['id']}/refunds", headers=live_key).status_code == 404
    assert_money_invariants()


def test_lists_only_show_the_keys_own_mode(api, live_merchant):
    live = pay(api, live_merchant.key("sk_live"), 500_000)
    test = pay(api, live_merchant.key("sk_test"), 300_000)
    refund(api, live_merchant.key("sk_test"), test["id"], 1_000)

    for key, intent, other in (("sk_live", live, test), ("sk_test", test, live)):
        headers = live_merchant.key(key)
        assert [i["id"] for i in api.get(INTENTS, headers=headers).json()] == [intent["id"]]
        ledger = api.get("/api/v1/wallet/ledger", headers=headers).json()
        assert ledger and {e["livemode"] for e in ledger} == {key == "sk_live"}
        assert other["id"] not in {e["reference_id"] for e in ledger}

    balances = {key: api.get("/api/v1/wallet/balance", headers=live_merchant.key(key)).json() for key in ("sk_live", "sk_test")}
    assert [(b["livemode"], b["available_balance_minor"]) for b in balances["sk_live"]] == [(True, 482_500)]
    assert [(b["livemode"], b["available_balance_minor"]) for b in balances["sk_test"]] == [(False, 288_300 - 1_000)]


def test_a_test_card_cannot_pay_a_live_payment(api, live_merchant):
    live_key = live_merchant.key("sk_live")
    intent_id = create_intent(api, live_key, 500_000).json()["id"]
    test_card = tokenize(api, live_merchant.key("sk_test"))

    response = confirm(api, live_key, intent_id, test_card)

    assert response.status_code == 404, response.text
    assert api.get(f"{INTENTS}/{intent_id}", headers=live_key).json()["status"] == "requires_payment_method"
    assert _wallets(live_merchant.id) == {}
    assert_money_invariants()


def test_one_idempotency_key_makes_one_payment_per_mode(api, live_merchant):
    live = create_intent(api, live_merchant.key("sk_live"), 5_000, idempotency_key="order-7")
    test = create_intent(api, live_merchant.key("sk_test"), 5_000, idempotency_key="order-7")
    again = create_intent(api, live_merchant.key("sk_test"), 5_000, idempotency_key="order-7")

    assert live.status_code == test.status_code == 201
    assert live.json()["id"] != test.json()["id"]
    assert again.json()["id"] == test.json()["id"]


# ---------- checkout (publishable key) ----------

def test_checkout_only_opens_payments_in_the_publishable_keys_mode(api, live_merchant):
    intent = create_intent(api, live_merchant.key("sk_live"), 500_000).json()
    secret = intent["client_secret"]
    url = f"/api/v1/checkout/payment-intents/{intent['id']}"

    assert api.get(url, params={"client_secret": secret}, headers=live_merchant.key("pk_test")).status_code == 404
    assert api.get(url, params={"client_secret": secret}, headers=live_merchant.key("pk_live")).status_code == 200

    card = api.post("/api/v1/checkout/payment-methods", json=TEST_CARD, headers=live_merchant.key("pk_live")).json()
    assert card["livemode"] is True
    paid = api.post(
        f"{url}/confirm",
        params={"client_secret": secret},
        json={"payment_method_id": card["id"]},
        headers=live_merchant.key("pk_live"),
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["status"] == "succeeded" and paid.json()["livemode"] is True
    assert_money_invariants()


# ---------- dashboard ----------

def test_the_dashboard_shows_test_data_unless_asked_for_live(api, live_merchant):
    live = pay(api, live_merchant.key("sk_live"), 500_000)
    test = pay(api, live_merchant.key("sk_test"), 300_000)
    owner = live_merchant.dashboard()

    def intent_ids(**params):
        response = api.get("/api/v1/dashboard/payment-intents", params=params, headers=owner)
        assert response.status_code == 200, response.text
        return [i["id"] for i in response.json()]

    assert intent_ids() == [test["id"]]
    assert intent_ids(mode="test") == [test["id"]]
    assert intent_ids(mode="live") == [live["id"]]
    assert api.get("/api/v1/dashboard/payment-intents", params={"mode": "prod"}, headers=owner).status_code == 422

    wallet = api.get("/api/v1/dashboard/wallet-balance", params={"mode": "live"}, headers=owner).json()
    assert [(w["livemode"], w["available_balance_minor"]) for w in wallet] == [(True, 482_500)]


def test_a_dashboard_refund_in_the_wrong_mode_is_a_404(api, live_merchant):
    live = pay(api, live_merchant.key("sk_live"), 500_000)
    url = f"/api/v1/dashboard/payment-intents/{live['id']}/refund"
    owner = live_merchant.dashboard()

    assert api.post(url, json={}, headers=owner).status_code == 404  # defaults to test mode
    refunded = api.post(url, params={"mode": "live"}, json={"amount_minor": 1_000}, headers=owner)
    assert refunded.status_code == 201, refunded.text
    assert refunded.json()["livemode"] is True
    assert_money_invariants()


# ---------- wallets and payouts ----------

def test_test_and_live_payments_credit_separate_wallets(api, live_merchant):
    pay(api, live_merchant.key("sk_live"), 500_000)
    pay(api, live_merchant.key("sk_test"), 300_000)
    assert _wallets(live_merchant.id) == {True: 482_500, False: 288_300}
    assert_money_invariants()


def test_the_sweep_pays_out_live_money_and_leaves_test_money_alone(api, live_merchant):
    pay(api, live_merchant.key("sk_live"), 500_000)
    pay(api, live_merchant.key("sk_test"), 300_000)

    swept = _sweep()

    assert [(s["merchant_id"], s["amount_minor"]) for s in swept] == [(live_merchant.id, 482_500)]
    assert _wallets(live_merchant.id) == {True: 0, False: 288_300}
    payouts = api.get("/api/v1/settlements/payouts", headers=live_merchant.key("sk_live")).json()
    assert [(p["amount_minor"], p["livemode"]) for p in payouts] == [(482_500, True)]
    assert api.get("/api/v1/settlements/payouts", headers=live_merchant.key("sk_test")).json() == []
    assert_money_invariants()


def test_a_merchant_whose_kyc_is_no_longer_approved_is_not_paid_out(api, live_merchant):
    pay(api, live_merchant.key("sk_live"), 500_000)
    db = SessionLocal()
    try:
        merchant = MerchantRepository(db).get_by_id(live_merchant.id)
        MerchantRepository(db).update_kyc_status(merchant, KycStatus.REJECTED, "documents expired")
    finally:
        db.close()

    assert _sweep() == []
    assert _wallets(live_merchant.id) == {True: 482_500}
    assert_money_invariants()


# ---------- webhooks ----------

def test_webhook_events_say_which_mode_they_come_from(api, live_merchant, monkeypatch):
    registered = api.post(
        "/api/v1/webhook-endpoints", json={"url": "https://merchant.example.com/hooks"}, headers=live_merchant.key("sk_live")
    )
    assert registered.status_code == 201, registered.text
    live = pay(api, live_merchant.key("sk_live"), 500_000)
    test = pay(api, live_merchant.key("sk_test"), 300_000)

    sent: list[dict] = []

    def fake_post(self, url, content, headers):
        sent.append(json.loads(content))
        return httpx.Response(200, text="ok")

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    db = SessionLocal()
    try:
        for delivery in db.query(WebhookDelivery).all():
            WebhookService(db).attempt_delivery(delivery.id)
    finally:
        db.close()

    by_intent = {body["data"]["payment_intent_id"]: body["livemode"] for body in sent}
    assert by_intent == {live["id"]: True, test["id"]: False}

    # The endpoint gets both modes, as each body says; the delivery log is split by mode
    for key in ("sk_live", "sk_test"):
        deliveries = api.get("/api/v1/webhook-endpoints/deliveries", headers=live_merchant.key(key)).json()
        assert len(deliveries) == 1, deliveries
