"""
PR 1.6: the ledger. post() is the only way to write to it and refuses anything that doesn't
balance, every event moves money between the right accounts, and two workers running the same
job never move it twice.

After every test the nightly reconciliation runs as well (conftest.books_add_up).
"""

import re
import threading
from decimal import Decimal

import pytest

from app.core.unit_of_work import unit_of_work
from app.models.ledger import LedgerAccountType, LedgerEntry, LedgerEntryType, WalletBalance
from app.models.settlement import Payout, PayoutStatus
from app.repositories.ledger_repository import LedgerRepository
from app.repositories.settlement_repository import SettlementRepository
from app.services.ledger_service import LedgerPostingError, LedgerService, LedgerTransaction, credit, debit
from app.services.settlement_service import SettlementService
from tests.support import (
    BACKEND_DIR,
    assert_money_invariants,
    confirm,
    create_intent,
    new_client,
    pay,
    refund,
    run_concurrently,
    session,
    slow_down,
    tokenize,
)

CASH = LedgerAccountType.PLATFORM_CASH
PAYABLE = LedgerAccountType.MERCHANT_PAYABLE
REVENUE = LedgerAccountType.PLATFORM_REVENUE


def _accounts(merchant, *, livemode: bool, currency: str = "KES") -> dict[str, int]:
    """What every account holds for this merchant, leaving out the empty ones."""
    with session() as db:
        repo = LedgerRepository(db)
        balances = {a.value: repo.balance(a, merchant.id, currency, livemode=livemode) for a in LedgerAccountType}
    return {account: amount for account, amount in balances.items() if amount}


def _wallet(merchant, *, livemode: bool) -> tuple[int, int] | None:
    """(available, settled), or None when there is no wallet yet."""
    with session() as db:
        wallet = db.query(WalletBalance).filter_by(merchant_id=merchant.id, currency="KES", livemode=livemode).one_or_none()
        return wallet and (wallet.available_balance_minor, wallet.total_settled_minor)


def _settle_with_processor() -> list[int]:
    with session() as db:
        return [settled["amount_minor"] for settled in SettlementService(db).settle_processor_receivables()]


def _sweep() -> list[int]:
    with session() as db:
        return [payout["amount_minor"] for payout in SettlementService(db).sweep_all_merchant_balances()]


def _pay_due_payouts() -> int:
    with session() as db:
        return len(SettlementService(db).process_due_payouts(ignore_date_check=True))


def _fail_payout(reason: str = "account closed") -> bool:
    with session() as db:
        payout = db.query(Payout).filter(Payout.status == PayoutStatus.IN_TRANSIT).one()
        return SettlementService(db).fail_payout(payout, reason)


def _transaction(merchant, *legs, entry_type=LedgerEntryType.ADJUSTMENT) -> LedgerTransaction:
    return LedgerTransaction(entry_type=entry_type, merchant_id=merchant.id, currency="KES", livemode=False, legs=legs)


# ---------- post() ----------

@pytest.mark.parametrize(
    "legs, complaint",
    [
        ([debit(CASH, 100, ""), credit(PAYABLE, 99, "")], "does not balance: debits 100, credits 99"),
        ([debit(CASH, 100, ""), debit(PAYABLE, 100, "")], "does not balance: debits 200, credits 0"),
        ([debit(CASH, 100, "")], "at least two legs, got 1"),
        ([], "at least two legs, got 0"),
        ([debit(CASH, 0, ""), credit(PAYABLE, 0, "")], "above zero"),
        ([debit(CASH, -100, ""), credit(PAYABLE, -100, "")], "above zero"),
        ([debit(CASH, 100.0, ""), credit(PAYABLE, 100.0, "")], "whole minor units"),
        ([debit(CASH, Decimal(100), ""), credit(PAYABLE, Decimal(100), "")], "whole minor units"),
        ([debit(CASH, True, ""), credit(PAYABLE, True, "")], "whole minor units"),
    ],
)
def test_a_transaction_that_cannot_be_right_is_refused(merchant, legs, complaint):
    with session() as db:
        with pytest.raises(LedgerPostingError, match=complaint):
            with unit_of_work(db):
                LedgerService(db).post(_transaction(merchant, *legs))
        assert db.query(LedgerEntry).count() == 0
    assert _wallet(merchant, livemode=False) is None


@pytest.mark.parametrize("fee_minor", [-1, 1_000, 1_001])
def test_a_fee_that_leaves_the_merchant_nothing_is_refused(merchant, fee_minor):
    with session() as db, pytest.raises(LedgerPostingError, match="Fee"):
        with unit_of_work(db):
            LedgerService(db).record_successful_payment(merchant.id, merchant.id, 1_000, "KES", fee_minor, livemode=False)


def test_the_legs_of_a_transaction_share_everything_but_their_own_side(merchant):
    legs = (debit(REVENUE, 700, "fee given back"), debit(CASH, 300, "goodwill"), credit(PAYABLE, 1_000, "credited"))
    with session() as db:
        with unit_of_work(db):
            group_id = LedgerService(db).post(_transaction(merchant, *legs))
        entries = db.query(LedgerEntry).all()

    assert {(e.account_type, e.direction, e.amount_minor, e.description) for e in entries} == {
        (leg.account, leg.direction, leg.amount_minor, leg.description) for leg in legs
    }
    shared = {(e.transaction_group_id, e.merchant_id, e.currency, e.livemode, e.entry_type) for e in entries}
    assert shared == {(group_id, merchant.id, "KES", False, LedgerEntryType.ADJUSTMENT)}


def test_the_wallet_follows_the_merchant_payable_legs_and_nothing_else(merchant):
    with session() as db:
        with unit_of_work(db):
            LedgerService(db).post(_transaction(merchant, debit(CASH, 500, ""), credit(REVENUE, 500, "")))
    assert _wallet(merchant, livemode=False) is None, "a transaction that owes the merchant nothing moved their wallet"

    with session() as db:
        with unit_of_work(db):
            LedgerService(db).post(_transaction(merchant, debit(REVENUE, 500, ""), credit(PAYABLE, 500, "")))
            LedgerService(db).post(_transaction(merchant, debit(PAYABLE, 700, ""), credit(REVENUE, 700, "")))
    # An adjustment is not a payout, so nothing counts as settled
    assert _wallet(merchant, livemode=False) == (-200, 0)


def test_nothing_but_post_writes_to_the_ledger_or_a_wallet():
    writes = re.compile(
        r"(?<!class )\b(LedgerEntry|WalletBalance)\("  # building a row
        r"|\b(insert|update|delete)\((LedgerEntry|WalletBalance)\b"
        r"|\.(add_entries|change_wallet)\("
        r"|(?i:\b(insert into|update|delete from)\s+(ledger_entries|wallet_balances)\b)"
    )
    writers = {
        path.relative_to(BACKEND_DIR).as_posix()
        for path in (BACKEND_DIR / "app").rglob("*.py")
        if writes.search(path.read_text())
    }
    assert writers == {"app/services/ledger_service.py", "app/repositories/ledger_repository.py"}


# ---------- where the money is after each event ----------

def test_money_follows_a_payment_from_the_card_to_the_merchants_bank(api, live_merchant):
    pay(api, live_merchant.key("sk_live"), 500_000)
    assert _accounts(live_merchant, livemode=True) == {
        "processor_receivable": 500_000, "merchant_payable": 482_500, "platform_revenue": 17_500,
    }

    assert _settle_with_processor() == [500_000]
    assert _accounts(live_merchant, livemode=True) == {
        "platform_cash": 500_000, "merchant_payable": 482_500, "platform_revenue": 17_500,
    }

    assert _sweep() == [482_500]
    assert _accounts(live_merchant, livemode=True) == {
        "platform_cash": 500_000, "payouts_in_transit": 482_500, "platform_revenue": 17_500,
    }
    assert _wallet(live_merchant, livemode=True) == (0, 482_500)

    assert _pay_due_payouts() == 1
    # The merchant has their money; what is left in the bank is exactly our fee
    assert _accounts(live_merchant, livemode=True) == {"platform_cash": 17_500, "platform_revenue": 17_500}
    assert _wallet(live_merchant, livemode=True) == (0, 482_500)
    assert_money_invariants()


def test_a_refund_comes_off_what_the_processor_owes_us(api, merchant):
    paid = pay(api, merchant.key("sk_test"), 500_000)
    assert refund(api, merchant.key("sk_test"), paid["id"], 200_000).status_code == 201

    assert _accounts(merchant, livemode=False) == {
        "processor_receivable": 300_000, "merchant_payable": 282_500, "platform_revenue": 17_500,
    }
    assert _settle_with_processor() == [300_000]
    assert_money_invariants()


def test_when_refunds_are_higher_than_payments_the_processor_takes_the_difference(api, merchant):
    paid = pay(api, merchant.key("sk_test"), 500_000)
    assert _settle_with_processor() == [500_000]
    assert refund(api, merchant.key("sk_test"), paid["id"], 200_000).status_code == 201
    assert _accounts(merchant, livemode=False)["processor_receivable"] == -200_000

    assert _settle_with_processor() == [-200_000]
    assert _accounts(merchant, livemode=False) == {
        "platform_cash": 300_000, "merchant_payable": 282_500, "platform_revenue": 17_500,
    }
    assert _settle_with_processor() == [], "nothing is open, so there is nothing to settle"
    assert_money_invariants()


def test_a_refund_after_the_payout_is_made_up_by_the_next_payments(api, live_merchant):
    headers = live_merchant.key("sk_live")
    paid = pay(api, headers, 500_000)
    assert _sweep() == [482_500]
    assert refund(api, headers, paid["id"], 200_000).status_code == 201
    assert _wallet(live_merchant, livemode=True) == (-200_000, 482_500)
    assert _sweep() == [], "a negative balance was paid out"

    pay(api, headers, 500_000)
    assert _sweep() == [282_500]
    assert _wallet(live_merchant, livemode=True) == (0, 765_000)
    assert_money_invariants()


def test_the_processor_settles_each_mode_and_currency_separately(api, live_merchant):
    pay(api, live_merchant.key("sk_live"), 500_000)
    pay(api, live_merchant.key("sk_test"), 300_000)
    headers = live_merchant.key("sk_test")
    dollars = create_intent(api, headers, 10_000, currency="usd").json()
    assert confirm(api, headers, dollars["id"], tokenize(api, headers)).json()["status"] == "succeeded"

    assert sorted(_settle_with_processor()) == [10_000, 300_000, 500_000]
    assert _accounts(live_merchant, livemode=True)["platform_cash"] == 500_000
    assert _accounts(live_merchant, livemode=False)["platform_cash"] == 300_000
    assert _accounts(live_merchant, livemode=False, currency="USD")["platform_cash"] == 10_000
    assert_money_invariants()


# ---------- failed payouts ----------

def test_a_failed_payout_goes_back_to_the_merchants_balance_and_out_with_the_next_sweep(api, live_merchant):
    pay(api, live_merchant.key("sk_live"), 500_000)
    assert _sweep() == [482_500]

    assert _fail_payout("account closed") is True

    with session() as db:
        payout = db.query(Payout).one()
        assert (payout.status, payout.failure_reason, payout.paid_at) == (PayoutStatus.FAILED, "account closed", None)
    assert _accounts(live_merchant, livemode=True) == {
        "processor_receivable": 500_000, "merchant_payable": 482_500, "platform_revenue": 17_500,
    }
    assert _wallet(live_merchant, livemode=True) == (482_500, 0), "a payout that failed still counts as settled"
    assert _pay_due_payouts() == 0, "a failed payout was marked paid"
    assert_money_invariants()

    assert _sweep() == [482_500]
    assert _pay_due_payouts() == 1
    assert _wallet(live_merchant, livemode=True) == (0, 482_500)
    assert_money_invariants()


def test_a_payout_ends_as_paid_or_failed_never_both(live_merchant, monkeypatch):
    pay(new_client(), live_merchant.key("sk_live"), 500_000)
    _sweep()

    # Both have read the payout as in transit, and go to finish it at the same moment
    ready = threading.Barrier(2)
    for step in ("mark_paid", "mark_failed"):
        def together(self, *args, original=getattr(SettlementRepository, step)):
            ready.wait(timeout=5)
            return original(self, *args)

        monkeypatch.setattr(SettlementRepository, step, together)

    paid, failed = run_concurrently(lambda: _pay_due_payouts() == 1, _fail_payout)

    assert paid != failed, f"exactly one should win, got paid={paid}, failed={failed}"
    assert_money_invariants()


# ---------- two workers, one job ----------

def test_two_workers_settling_with_the_processor_book_the_deposit_once(merchant, monkeypatch):
    pay(new_client(), merchant.key("sk_test"), 500_000)
    slow_down(monkeypatch, LedgerRepository, "list_open_receivables")  # both see the same open balance

    deposits = run_concurrently(_settle_with_processor, _settle_with_processor)

    assert sorted(deposits) == [[], [500_000]]
    assert _accounts(merchant, livemode=False)["platform_cash"] == 500_000
    assert_money_invariants()


def test_a_payment_landing_during_a_settlement_waits_and_is_left_for_the_next_one(merchant, monkeypatch):
    headers = merchant.key("sk_test")
    setup = new_client()
    pay(setup, headers, 500_000)
    second_intent, card = create_intent(setup, headers, 100_000).json()["id"], tokenize(setup, headers)

    landed = {}
    original = LedgerService.record_processor_settlement

    def let_a_payment_land_first(self, *args, **kwargs):
        if "thread" not in landed:
            def second_payment():
                landed["response"] = confirm(new_client(), headers, second_intent, card)

            landed["thread"] = threading.Thread(target=second_payment, daemon=True)
            landed["thread"].start()
            landed["thread"].join(timeout=1)  # it has to wait for the wallet this settlement has locked
            landed["waited"] = landed["thread"].is_alive()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(LedgerService, "record_processor_settlement", let_a_payment_land_first)

    assert _settle_with_processor() == [500_000]
    landed["thread"].join(timeout=10)

    assert landed["waited"], "the payment changed the ledger in the middle of the settlement"
    assert landed["response"].json()["status"] == "succeeded"
    assert _accounts(merchant, livemode=False)["processor_receivable"] == 100_000
    assert _settle_with_processor() == [100_000]
    assert_money_invariants()
