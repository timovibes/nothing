"""
PR 1.2: money columns are bigint, and the database itself refuses duplicate intents for one
idempotency key, a second wallet for the same merchant and currency, and amounts that are
zero or negative, whatever the application code does.
"""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.database import SessionLocal
from app.models.ledger import WalletBalance
from app.repositories.ledger_repository import LedgerRepository
from app.services.settlement_service import SettlementService
from tests.support import (
    assert_money_invariants,
    confirm,
    create_intent,
    create_merchant,
    new_client,
    pay,
    refund,
    run_concurrently,
    slow_down,
    tokenize,
)

INT4_MAX = 2**31 - 1


def _wallets(merchant_id) -> list[WalletBalance]:
    db = SessionLocal()
    try:
        return db.query(WalletBalance).filter(WalletBalance.merchant_id == merchant_id).all()
    finally:
        db.close()


def test_a_payment_above_the_old_32_bit_limit_is_stored_and_credited_in_full(api, merchant, admin_headers):
    headers = merchant.key("sk_test")
    held = pay(api, headers, 3_000_000_000)  # KES 30 million: high value, so it waits for review
    assert held["amount_minor"] == 3_000_000_000

    case_id = api.get("/api/v1/fraud/cases/pending", headers=admin_headers).json()[0]["id"]
    assert api.post(f"/api/v1/fraud/cases/{case_id}/decide", json={"approved": True}, headers=admin_headers).status_code == 200

    fee = round(3_000_000_000 * 0.029) + 3_000
    [wallet] = _wallets(merchant.id)
    assert wallet.available_balance_minor == 3_000_000_000 - fee > INT4_MAX
    assert_money_invariants()


@pytest.mark.parametrize("amount", [1_000_000_000_001, 10**30])
def test_an_absurd_amount_is_a_validation_error_not_a_crash(api, merchant, amount):
    response = create_intent(new_client(raise_server_exceptions=False), merchant.key("sk_test"), amount)
    assert response.status_code == 422


def test_one_idempotency_key_can_be_used_by_different_merchants(api, merchant):
    other = create_merchant()
    mine = create_intent(api, merchant.key("sk_test"), 5_000, idempotency_key="order-1")
    theirs = create_intent(api, other.key("sk_test"), 5_000, idempotency_key="order-1")
    assert mine.status_code == theirs.status_code == 201
    assert mine.json()["id"] != theirs.json()["id"]


def test_a_merchants_first_two_payments_racing_share_one_wallet(merchant, monkeypatch):
    headers = merchant.key("sk_test")
    setup = new_client()
    attempts = [(create_intent(setup, headers, 500_000).json()["id"], tokenize(setup, headers)) for _ in range(2)]

    # Both confirms find no wallet, then both try to create one
    slow_down(monkeypatch, LedgerRepository, "find_wallet")

    def attempt(intent_id, payment_method_id):
        return lambda: confirm(new_client(raise_server_exceptions=False), headers, intent_id, payment_method_id)

    responses = run_concurrently(*(attempt(*each) for each in attempts))

    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    assert [r.json()["status"] for r in responses] == ["succeeded", "succeeded"]
    [wallet] = _wallets(merchant.id)
    assert wallet.available_balance_minor == 2 * 482_500
    assert_money_invariants()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE payment_intents SET amount_minor = 0",
        "UPDATE refunds SET amount_minor = -100",
        "UPDATE payouts SET amount_minor = 0",
        "UPDATE ledger_entries SET amount_minor = -1",
        "UPDATE wallet_balances SET total_settled_minor = -1",
    ],
)
def test_the_database_refuses_zero_and_negative_amounts(api, live_merchant, statement):
    headers = live_merchant.key("sk_live")
    paid = pay(api, headers, 500_000)
    assert refund(api, headers, paid["id"], 100_000).status_code == 201
    db = SessionLocal()
    try:
        SettlementService(db).sweep_all_merchant_balances()  # so there is a payout row
        with pytest.raises(IntegrityError, match="violates check constraint"):
            db.execute(text(statement))
        db.rollback()
    finally:
        db.close()


def test_the_database_refuses_a_second_wallet_for_the_same_merchant_currency_and_mode(merchant):
    db = SessionLocal()
    try:
        for _ in range(2):
            db.add(WalletBalance(id=uuid.uuid4(), merchant_id=merchant.id, currency="KES", livemode=False,
                                 available_balance_minor=0, total_settled_minor=0))
        with pytest.raises(IntegrityError, match="uq_wallet_balances_merchant_currency_mode"):
            db.flush()
        db.rollback()
    finally:
        db.close()
