"""
The PR 1.6 migration (f18b6d2c7a45) on real data. Before it, a payment counted as cash at once
and a payout as gone the moment it was sent. After it, a payout that was still on its way must
leave our cash exactly once, and going back must give the old books again.

These tests move the test database back before that revision and always put it back at head.
"""

import uuid

from sqlalchemy import text

from app.core.database import engine
from app.models.ledger import LedgerAccountType
from app.repositories.ledger_repository import LedgerRepository
from app.services.settlement_service import SettlementService
from tests.support import (
    MIGRATIONS,
    assert_books_add_up,
    assert_money_invariants,
    migrate,
    pay,
    refund,
    session,
)

PREVIOUS = "e7a3c51b9d24"  # the revision before f18b6d2c7a45
BEFORE_LIVEMODE = "b4d81f6e0a92"  # the revision before c9e27a4f13d8, which rebuilds every wallet from the ledger


def _accounts(merchant) -> dict[str, int]:
    with session() as db:
        repo = LedgerRepository(db)
        balances = {a.value: repo.balance(a, merchant.id, "KES", livemode=True) for a in LedgerAccountType}
    return {account: amount for account, amount in balances.items() if amount}


def _wallets() -> set:
    with engine.connect() as conn:
        return set(conn.execute(text(
            "SELECT merchant_id, currency, livemode, available_balance_minor, total_settled_minor FROM wallet_balances"
        )).all())


def _run(step: str):
    with session() as db:
        return getattr(SettlementService(db), step)()


def _post_the_old_way(conn, merchant, entry_type: str, *legs) -> uuid.UUID:
    group_id = uuid.uuid4()
    for account, direction, amount in legs:
        conn.execute(
            text(
                "INSERT INTO ledger_entries (id, transaction_group_id, account_type, merchant_id, direction, amount_minor,"
                " livemode, currency, entry_type) VALUES (gen_random_uuid(), :group, CAST(:account AS ledgeraccounttype),"
                " :merchant, CAST(:direction AS ledgerentrydirection), :amount, true, 'KES', CAST(:type AS ledgerentrytype))"
            ),
            {"group": group_id, "account": account, "merchant": merchant.id, "direction": direction, "amount": amount, "type": entry_type},
        )
    return group_id


def _pay_out_the_old_way(conn, merchant, amount: int, status: str) -> None:
    group_id = _post_the_old_way(
        conn, merchant, "PAYOUT", ("PLATFORM_CASH", "CREDIT", amount), ("MERCHANT_PAYABLE", "DEBIT", amount)
    )
    conn.execute(
        text(
            "INSERT INTO payouts (id, merchant_id, amount_minor, livemode, currency, status, expected_arrival_at,"
            " ledger_transaction_group_id) VALUES (gen_random_uuid(), :merchant, :amount, true, 'KES',"
            " CAST(:status AS payoutstatus), now(), :group)"
        ),
        {"merchant": merchant.id, "amount": amount, "status": status, "group": group_id},
    )


def test_a_payout_in_transit_during_the_upgrade_leaves_our_cash_once(live_merchant, back_to_head):
    engine.dispose()
    migrate("downgrade", PREVIOUS)
    with engine.begin() as conn:
        _post_the_old_way(
            conn, live_merchant, "PAYMENT_SETTLEMENT",
            ("PLATFORM_CASH", "DEBIT", 500_000), ("MERCHANT_PAYABLE", "CREDIT", 482_500), ("PLATFORM_REVENUE", "CREDIT", 17_500),
        )
        _post_the_old_way(conn, live_merchant, "REFUND", ("PLATFORM_CASH", "CREDIT", 20_000), ("MERCHANT_PAYABLE", "DEBIT", 20_000))
        _pay_out_the_old_way(conn, live_merchant, 100_000, "PAID")
        _pay_out_the_old_way(conn, live_merchant, 200_000, "IN_TRANSIT")
        conn.execute(
            text(
                "INSERT INTO wallet_balances (id, merchant_id, currency, livemode, available_balance_minor, total_settled_minor)"
                " VALUES (gen_random_uuid(), :merchant, 'KES', true, 162500, 300000)"
            ),
            {"merchant": live_merchant.id},
        )

    migrate("upgrade", "head")

    assert_books_add_up()
    # Only the payout still on its way moved: 500,000 in, less the refund and the payout that arrived
    assert _accounts(live_merchant) == {
        "platform_cash": 380_000, "payouts_in_transit": 200_000, "merchant_payable": 162_500, "platform_revenue": 17_500,
    }
    assert _run("settle_processor_receivables") == [], "an old payment would be collected from the processor a second time"

    assert len(_run("process_due_payouts")) == 1
    assert _accounts(live_merchant) == {"platform_cash": 180_000, "merchant_payable": 162_500, "platform_revenue": 17_500}


def test_downgrade_gives_the_old_books_back_and_upgrading_again_still_adds_up(api, live_merchant, back_to_head):
    headers = live_merchant.key("sk_live")

    def sweep_and(finish: str | None):
        assert len(_run("sweep_all_merchant_balances")) == 1
        with session() as db:
            service = SettlementService(db)
            if finish == "paid":
                assert len(service.process_due_payouts(ignore_date_check=True)) == 1
            elif finish == "failed":
                [payout] = service.repo.get_due_in_transit_payouts(ignore_date_check=True)
                assert service.fail_payout(payout, "account closed")

    # One of everything: a payout that arrived, one that failed (and is swept again), one still on
    # its way, refunds, a deposit from the processor, and payments it hasn't settled yet
    first = pay(api, headers, 500_000)
    sweep_and("paid")
    assert len(_run("settle_processor_receivables")) == 1
    pay(api, headers, 500_000)
    sweep_and("failed")
    sweep_and(None)
    assert refund(api, headers, first["id"], 20_000).status_code == 201
    pay(api, headers, 300_000)
    wallets = _wallets()
    assert {(w.available_balance_minor, w.total_settled_minor) for w in wallets} == {(288_300 - 20_000, 2 * 482_500)}
    assert_money_invariants()

    engine.dispose()
    migrate("downgrade", PREVIOUS)

    with engine.connect() as conn:
        cash_flow = dict(conn.execute(text(
            "SELECT account_type::text, SUM(CASE WHEN direction = 'DEBIT' THEN amount_minor ELSE -amount_minor END)::bigint"
            " FROM ledger_entries GROUP BY account_type"
        )).all())
        rebuilt = conn.execute(text(MIGRATIONS.get_revision("c9e27a4f13d8").module.WALLET_FROM_LEDGER)).one()
        referenced = conn.execute(text("SELECT count(*) FROM ledger_entries WHERE entry_type = 'PAYOUT' AND reference_id IS NOT NULL")).scalar()
    # 1,300,000 of payments less the refund and both payouts, as the old code would have posted them
    assert cash_flow == {
        "PLATFORM_CASH": 1_300_000 - 20_000 - 2 * 482_500, "MERCHANT_PAYABLE": -(288_300 - 20_000), "PLATFORM_REVENUE": -(2 * 17_500 + 11_700),
    }
    assert (rebuilt.available, rebuilt.settled) == (288_300 - 20_000, 2 * 482_500), "older migrations would rebuild the wallet wrong"
    assert referenced == 0
    assert _wallets() == wallets

    migrate("upgrade", "head")

    assert _wallets() == wallets
    assert_books_add_up()
    assert_money_invariants()


def test_a_failed_payout_does_not_count_as_paid_out_on_the_way_through_older_migrations(api, live_merchant, back_to_head):
    pay(api, live_merchant.key("sk_live"), 500_000)
    assert len(_run("sweep_all_merchant_balances")) == 1
    with session() as db:
        service = SettlementService(db)
        [payout] = service.repo.get_due_in_transit_payouts(ignore_date_check=True)
        assert service.fail_payout(payout, "account closed")
    assert _accounts(live_merchant)["merchant_payable"] == 482_500

    engine.dispose()
    migrate("downgrade", BEFORE_LIVEMODE)
    migrate("upgrade", "head")

    live = {(w.available_balance_minor, w.total_settled_minor) for w in _wallets() if w.livemode}
    assert live == {(482_500, 0)}
    assert_books_add_up()
