"""
Money arithmetic (PR 1.5): only known, enabled currencies can be charged, each within its own
limits; fees come from the merchant's pricing plan, worked out with Decimal and fixed when the
payment is confirmed; and every processor result keeps the processor's reference.
"""

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.core.database import SessionLocal, engine
from app.core.money import format_minor
from app.models.identity import UserRole
from app.models.ledger import LedgerAccountType, LedgerEntry
from app.models.payment import PaymentIntent
from app.schemas.merchant import MerchantCreateRequest
from app.services.merchant_service import MerchantService
from app.services.payment_service import PaymentService
from app.services.pricing_service import calculate_fee
from tests.support import (
    _create_user,
    assert_money_invariants,
    confirm,
    create_intent,
    migrate,
    pay,
    tokenize,
)

KES_FEE = lambda amount: calculate_fee(amount, 290, 3_000)  # noqa: E731  the seeded KES default


def _ledger_fee(intent_id) -> list[int]:
    db = SessionLocal()
    try:
        return [
            e.amount_minor
            for e in db.query(LedgerEntry).filter(
                LedgerEntry.reference_id == uuid.UUID(str(intent_id)),
                LedgerEntry.account_type == LedgerAccountType.PLATFORM_REVENUE,
            )
        ]
    finally:
        db.close()


def _set_plan(api, admin_headers, merchant, currency, bps, fixed):
    response = api.put(
        f"/api/v1/admin/merchants/{merchant.id}/pricing/{currency}",
        json={"percentage_bps": bps, "fixed_fee_minor": fixed},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


def _sql(statement: str, **params):
    with engine.begin() as conn:
        conn.execute(text(statement), params)


# ---------- arithmetic ----------

@pytest.mark.parametrize(
    "amount, bps, fixed, fee",
    [
        (500, 290, 0, 15),  # 14.5 rounds half up; Python's round() would give 14
        (150, 290, 0, 4),  # 4.35
        (500_000, 290, 3_000, 17_500),
        (9_999_999_999, 290, 3_000, 290_003_000),  # 289,999,999.97 -- exact, no float drift
        (12_345, 0, 0, 0),
        (12_345, 10_000, 0, 12_345),
    ],
)
def test_fees_are_decimal_basis_points_rounded_half_up_plus_the_fixed_fee(amount, bps, fixed, fee):
    assert calculate_fee(amount, bps, fixed) == fee


@pytest.mark.parametrize(
    "amount, places, shown",
    [(150_000, 2, "1,500.00"), (5, 2, "0.05"), (1_500, 0, "1,500"), (1_500, 3, "1.500"), (0, 2, "0.00")],
)
def test_amounts_are_shown_with_the_currencys_own_decimal_places(amount, places, shown):
    assert format_minor(amount, places) == shown


# ---------- currencies ----------

def test_the_currency_list_is_public_and_shows_only_enabled_currencies(api):
    _sql("UPDATE currencies SET is_enabled = FALSE WHERE code = 'JPY'")
    response = api.get("/api/v1/currencies")
    assert response.status_code == 200
    by_code = {c["code"]: c for c in response.json()}
    assert "JPY" not in by_code
    assert by_code["KES"] == {
        "code": "KES", "name": "Kenyan Shilling", "decimal_places": 2,
        "min_charge_minor": 5_000, "max_charge_minor": 9_999_999_999,
    }
    assert by_code["UGX"]["decimal_places"] == 0 and by_code["KWD"]["decimal_places"] == 3


@pytest.mark.parametrize("currency", ["XYZ", "JPY"])
def test_an_unknown_or_disabled_currency_is_refused(api, merchant, currency):
    _sql("UPDATE currencies SET is_enabled = FALSE WHERE code = 'JPY'")
    response = create_intent(api, merchant.key("sk_test"), 5_000, currency=currency)
    assert response.status_code == 422
    assert response.json()["detail"] == f"Currency '{currency}' is not supported"


@pytest.mark.parametrize("currency", ["K3S", "KE", "KESS"])
def test_a_malformed_currency_code_is_a_validation_error(api, merchant, currency):
    assert create_intent(api, merchant.key("sk_test"), 5_000, currency=currency).status_code == 422


def test_currency_codes_are_stored_upper_case(api, merchant):
    created = create_intent(api, merchant.key("sk_test"), 5_000, currency="usd")
    assert created.status_code == 201, created.text
    assert created.json()["currency"] == "USD"


@pytest.mark.parametrize(
    "currency, amount, status",
    [
        ("KES", 4_999, 422), ("KES", 5_000, 201), ("KES", 9_999_999_999, 201), ("KES", 10_000_000_000, 422),
        ("UGX", 999, 422), ("UGX", 1_000, 201), ("UGX", 99_999_999, 201), ("UGX", 100_000_000, 422),
        ("USD", 49, 422), ("USD", 50, 201),
    ],
)
def test_each_currency_has_its_own_minimum_and_maximum(api, merchant, currency, amount, status):
    response = create_intent(api, merchant.key("sk_test"), amount, currency=currency)
    assert response.status_code == status, response.text


def test_a_merchant_can_only_sign_up_with_an_enabled_currency():
    db = SessionLocal()
    try:
        user = _create_user(db, UserRole.MERCHANT_OWNER, f"owner-{uuid.uuid4().hex[:8]}@example.com")
        request = MerchantCreateRequest(business_name="Shop", business_email=user.email, default_currency="XYZ")
        with pytest.raises(HTTPException) as refused:
            MerchantService(db).create_merchant_for_user(user, request)
        assert refused.value.status_code == 422

        request = MerchantCreateRequest(business_name="Shop", business_email=user.email, default_currency="ugx")
        assert MerchantService(db).create_merchant_for_user(user, request).default_currency == "UGX"
    finally:
        db.close()


# ---------- fees ----------

def test_the_fee_is_stored_on_the_payment_and_matches_the_ledger(api, merchant):
    paid = pay(api, merchant.key("sk_test"), 500_000)
    assert paid["fee_minor"] == KES_FEE(500_000) == 17_500
    assert _ledger_fee(paid["id"]) == [17_500]
    assert_money_invariants()


def test_a_zero_decimal_currency_is_charged_and_shown_in_whole_units(api, merchant, mailbox):
    headers = merchant.key("sk_test")
    created = create_intent(api, headers, 10_000, currency="UGX").json()
    paid = confirm(api, headers, created["id"], tokenize(api, headers)).json()

    assert paid["status"] == "succeeded"
    assert paid["fee_minor"] == calculate_fee(10_000, 290, 500) == 790
    assert "Payment received: UGX 10,000" in mailbox.subjects()
    assert_money_invariants()


def test_a_merchants_own_plan_overrides_the_default(api, merchant, admin_headers):
    plans = _set_plan(api, admin_headers, merchant, "kes", 100, 1_000)
    assert {"currency": "KES", "percentage_bps": 100, "fixed_fee_minor": 1_000, "is_custom": True} in plans

    paid = pay(api, merchant.key("sk_test"), 500_000)
    assert paid["fee_minor"] == 5_000 + 1_000

    dashboard = api.get("/api/v1/dashboard/pricing", headers=merchant.dashboard()).json()
    kes = next(p for p in dashboard if p["currency"] == "KES")
    assert kes == {"currency": "KES", "percentage_bps": 100, "fixed_fee_minor": 1_000, "is_custom": True}

    reset = api.delete(f"/api/v1/admin/merchants/{merchant.id}/pricing/KES", headers=admin_headers)
    assert reset.status_code == 200
    assert pay(api, merchant.key("sk_test"), 500_000)["fee_minor"] == 17_500
    assert_money_invariants()


def test_only_admins_set_pricing_and_only_for_real_merchants(api, merchant, admin_headers):
    body = {"percentage_bps": 0, "fixed_fee_minor": 0}
    url = f"/api/v1/admin/merchants/{merchant.id}/pricing/KES"
    assert api.put(url, json=body, headers=merchant.dashboard()).status_code == 403
    assert api.put(f"/api/v1/admin/merchants/{uuid.uuid4()}/pricing/KES", json=body, headers=admin_headers).status_code == 404
    assert api.put(f"/api/v1/admin/merchants/{merchant.id}/pricing/XYZ", json=body, headers=admin_headers).status_code == 422
    too_much = {"percentage_bps": 10_001, "fixed_fee_minor": 0}
    assert api.put(url, json=too_much, headers=admin_headers).status_code == 422


def test_a_zero_fee_plan_pays_the_merchant_everything(api, merchant, admin_headers):
    _set_plan(api, admin_headers, merchant, "KES", 0, 0)
    paid = pay(api, merchant.key("sk_test"), 500_000)

    assert paid["fee_minor"] == 0
    assert _ledger_fee(paid["id"]) == []  # no zero-amount revenue entry
    assert api.get("/api/v1/wallet/balance", headers=merchant.key("sk_test")).json()[0]["available_balance_minor"] == 500_000
    assert_money_invariants()


def test_an_amount_the_merchants_fee_would_eat_is_refused_when_created(api, merchant, admin_headers):
    _set_plan(api, admin_headers, merchant, "KES", 290, 10_000)  # KES 100 fixed
    response = create_intent(api, merchant.key("sk_test"), 10_000)  # KES 100.00, above the KES 50 minimum
    assert response.status_code == 422
    assert "too small" in response.json()["detail"]


def test_a_fee_raised_after_creation_is_refused_at_confirm_before_the_card_is_charged(api, merchant, admin_headers, monkeypatch):
    headers = merchant.key("sk_test")
    intent_id = create_intent(api, headers, 10_000).json()["id"]
    _set_plan(api, admin_headers, merchant, "KES", 290, 10_000)

    charged = []
    monkeypatch.setattr(PaymentService, "_authorize", lambda self, charge: charged.append(charge))
    response = confirm(api, headers, intent_id, tokenize(api, headers))

    assert response.status_code == 422, response.text
    assert charged == []
    intent = api.get(f"/api/v1/payments/payment-intents/{intent_id}", headers=headers).json()
    assert intent["status"] == "requires_payment_method" and intent["fee_minor"] is None
    assert_money_invariants()


def test_the_fee_is_fixed_at_confirm_even_if_the_plan_changes_during_the_charge(api, merchant, admin_headers, monkeypatch):
    headers = merchant.key("sk_test")
    intent_id = create_intent(api, headers, 500_000).json()["id"]
    original = PaymentService._authorize

    def plan_changes_meanwhile(self, charge):
        _set_plan(api, admin_headers, merchant, "KES", 5_000, 0)  # 50%, while the processor works
        return original(self, charge)

    monkeypatch.setattr(PaymentService, "_authorize", plan_changes_meanwhile)
    paid = confirm(api, headers, intent_id, tokenize(api, headers)).json()

    assert paid["status"] == "succeeded"
    assert paid["fee_minor"] == 17_500
    assert _ledger_fee(intent_id) == [17_500]
    assert_money_invariants()


def test_the_database_refuses_a_fee_as_large_as_the_payment(api, merchant):
    intent_id = create_intent(api, merchant.key("sk_test"), 5_000).json()["id"]
    with pytest.raises(Exception, match="ck_payment_intents_fee_below_amount"):
        _sql("UPDATE payment_intents SET fee_minor = amount_minor WHERE id = :id", id=intent_id)


# ---------- processor reference ----------

@pytest.mark.parametrize("amount, status", [(500_000, "succeeded"), (500_001, "declined"), (500_003, "processing")])
def test_every_processor_result_keeps_the_processors_reference(api, merchant, amount, status):
    headers = merchant.key("sk_test")
    intent_id = create_intent(api, headers, amount).json()["id"]
    assert api.get(f"/api/v1/payments/payment-intents/{intent_id}", headers=headers).json()["processor_reference"] is None

    confirmed = confirm(api, headers, intent_id, tokenize(api, headers)).json()

    assert confirmed["status"] == status
    assert confirmed["processor_reference"].startswith("sbx_")
    assert_money_invariants()


# ---------- the migration ----------

def test_the_migration_keeps_the_fee_each_old_payment_actually_paid(api, merchant, back_to_head):
    paid = pay(api, merchant.key("sk_test"), 500_000)
    unpaid = create_intent(api, merchant.key("sk_test"), 300_000).json()

    engine.dispose()
    migrate("downgrade", "c9e27a4f13d8")
    migrate("upgrade", "head")

    db = SessionLocal()
    try:
        assert db.get(PaymentIntent, uuid.UUID(paid["id"])).fee_minor == 17_500
        assert db.get(PaymentIntent, uuid.UUID(unpaid["id"])).fee_minor is None
    finally:
        db.close()
    assert_money_invariants()


def test_the_migration_refuses_a_currency_it_does_not_know(api, merchant, back_to_head):
    create_intent(api, merchant.key("sk_test"), 5_000)
    engine.dispose()
    migrate("downgrade", "c9e27a4f13d8")
    _sql("UPDATE payment_intents SET currency = 'XAU'")

    with pytest.raises(RuntimeError, match=r"currencies this migration doesn't seed: \['XAU'\]"):
        migrate("upgrade", "head")
