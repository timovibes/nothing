"""
PR 1.6: the nightly check of the books. It finds every way the ledger, the wallets and the
payouts can disagree, never raises a false alarm while payments are coming in, freezes the
payouts of a merchant whose live money doesn't add up, and tells the admins.
"""

import logging
import threading
import time
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.core.celery_app import celery_app
from app.core.unit_of_work import unit_of_work
from app.models.identity import User, UserRole
from app.models.ledger import WalletBalance
from app.models.merchant import Merchant
from app.models.reconciliation import ReconciliationRun
from app.models.settlement import Payout, PayoutStatus
from app.repositories.merchant_repository import MerchantRepository
from app.repositories.settlement_repository import SettlementRepository
from app.services.email_adapter import EmailSendResult
from app.services.notification_service import ALERT_PROBLEM_LIMIT, build_ledger_mismatch_alert
from app.services.reconciliation_service import ReconciliationService
from app.services.settlement_service import SettlementService
from app.workers.settlement_tasks import reconcile_ledger_task, settle_processor_receivables_task
from tests.support import (
    assert_books_add_up,
    assert_money_invariants,
    create_admin_headers,
    create_merchant,
    new_client,
    pay,
    refund,
    session,
)

RUNS = "/api/v1/admin/reconciliation/runs"


def _run() -> ReconciliationRun:
    with session() as db:
        run = ReconciliationService(db).run()
        db.refresh(run)
        db.expunge(run)
        return run


def _sweep() -> list:
    """The merchants that were paid out."""
    with session() as db:
        return [payout["merchant_id"] for payout in SettlementService(db).sweep_all_merchant_balances()]


def _sql(statement: str, **params) -> None:
    """A change behind the application's back: a bug, or somebody with a database console."""
    with session() as db:
        assert db.execute(text(statement), params).rowcount > 0, f"changed nothing: {statement}"
        db.commit()


def _add_to_wallet(merchant, amount_minor: int, *, livemode: bool = True) -> None:
    _sql(
        "UPDATE wallet_balances SET available_balance_minor = available_balance_minor + :amount "
        "WHERE merchant_id = :merchant AND livemode = :livemode",
        amount=amount_minor, merchant=merchant.id, livemode=livemode,
    )


def _frozen(merchant) -> tuple:
    with session() as db:
        row = db.get(Merchant, merchant.id)
        return row.payouts_frozen_at, row.payouts_frozen_reason


def _unfreeze(api, merchant, headers):
    return api.post(f"/api/v1/admin/merchants/{merchant.id}/unfreeze-payouts", headers=headers)


# ---------- finding what is wrong ----------

def test_a_clean_check_is_stored_and_bothers_nobody(api, live_merchant, admin_headers, mailbox):
    paid = pay(api, live_merchant.key("sk_live"), 500_000)
    refund(api, live_merchant.key("sk_live"), paid["id"], 1_000)
    pay(api, live_merchant.key("sk_test"), 300_000)
    mailbox.sent.clear()

    run = _run()

    assert (run.wallets_checked, run.transactions_checked, run.mismatches) == (2, 3, [])
    assert _frozen(live_merchant) == (None, None)
    assert mailbox.sent == []


# Every way the books can break: (what somebody did, which checks see it, what the admin reads).
# The merchant has one live payment of KES 5,000.00 (fee 175.00) that was swept into a payout still
# in transit, and a second one of KES 5,000.00 since.
BREAKAGES = {
    "wallet balance changed": (
        "UPDATE wallet_balances SET available_balance_minor = available_balance_minor + 1", {"wallet"},
        "The wallet's available balance is KES 4,825.01, but the ledger says KES 4,825.00.",
    ),
    "wallet settled total changed": (
        "UPDATE wallet_balances SET total_settled_minor = 0", {"wallet"},
        "The wallet says KES 0.00 was paid out, but the ledger says KES 4,825.00.",
    ),
    "wallet deleted": (
        "DELETE FROM wallet_balances", {"wallet"},
        "The wallet's available balance is KES 0.00, but the ledger says KES 4,825.00.",
    ),
    "entry amount changed": (
        "UPDATE ledger_entries SET amount_minor = amount_minor + 1 WHERE account_type = 'PLATFORM_REVENUE'", {"transaction"},
        "its debits are KES 5,000.00 and its credits KES 5,000.01",
    ),
    "entry deleted": (
        "DELETE FROM ledger_entries WHERE account_type = 'PROCESSOR_RECEIVABLE'", {"transaction"},
        "its debits are KES 0.00 and its credits KES 5,000.00",
    ),
    "entry moved to another account": (
        "UPDATE ledger_entries SET account_type = 'PLATFORM_REVENUE' WHERE account_type = 'MERCHANT_PAYABLE' AND direction = 'CREDIT'",
        {"wallet"}, "The wallet's available balance is KES 4,825.00, but the ledger says KES -4,825.00.",
    ),
    "entry in another currency": (
        "UPDATE ledger_entries SET currency = 'USD' WHERE account_type = 'PLATFORM_REVENUE'", {"transaction"},
        "it mixes currencies",
    ),
    "entry in the other mode": (
        "UPDATE ledger_entries SET livemode = false WHERE account_type = 'PLATFORM_REVENUE'", {"transaction"},
        "it mixes test and live money",
    ),
    "payout marked paid without posting it": (
        "UPDATE payouts SET status = 'PAID'", {"payout"},
        "should have KES 0.00 in transit, but the ledger has KES 4,825.00.",
    ),
    "payout amount changed": (
        "UPDATE payouts SET amount_minor = 1", {"payout"},
        "should have KES 0.01 in transit, but the ledger has KES 4,825.00.",
    ),
    "payout deleted": (
        "DELETE FROM payouts", {"payout"},
        "should have KES 0.00 in transit, but the ledger has KES 4,825.00.",
    ),
}


@pytest.mark.breaks_the_books
@pytest.mark.parametrize("statement, checks, detail", BREAKAGES.values(), ids=BREAKAGES.keys())
def test_every_way_the_books_can_break_is_found_and_freezes_payouts(api, live_merchant, statement, checks, detail):
    pay(api, live_merchant.key("sk_live"), 500_000)
    assert _sweep() == [live_merchant.id]
    pay(api, live_merchant.key("sk_live"), 500_000)
    assert_books_add_up()

    _sql(statement)
    run = _run()

    assert {m["check"] for m in run.mismatches} == checks
    assert any(detail in m["detail"] for m in run.mismatches), [m["detail"] for m in run.mismatches]
    assert {(m["merchant_id"], m["business_name"], m["livemode"]) for m in run.mismatches} == {(str(live_merchant.id), "Test Shop", True)}
    assert _frozen(live_merchant)[0] is not None


@pytest.mark.breaks_the_books
def test_a_wallet_with_money_the_ledger_knows_nothing_about_is_found(live_merchant):
    with session() as db:
        db.add(WalletBalance(merchant_id=live_merchant.id, currency="KES", livemode=True,
                             available_balance_minor=1_000_000, total_settled_minor=0))
        db.commit()

    [mismatch] = _run().mismatches

    assert mismatch["detail"] == "The wallet's available balance is KES 10,000.00, but the ledger says KES 0.00."
    assert _sweep() == [], "money the ledger knows nothing about was paid out"


@pytest.mark.breaks_the_books
def test_a_transaction_shared_by_two_merchants_freezes_both(api):
    first, second = create_merchant(live=True), create_merchant(live=True)
    pay(api, first.key("sk_live"), 500_000)
    _sql("UPDATE ledger_entries SET merchant_id = :other WHERE account_type = 'PLATFORM_REVENUE'", other=second.id)

    run = _run()

    assert {(m["check"], m["merchant_id"]) for m in run.mismatches} == {("transaction", str(first.id)), ("transaction", str(second.id))}
    assert "it mixes merchants" in run.mismatches[0]["detail"]
    assert _frozen(first)[0] and _frozen(second)[0]


def test_payments_coming_in_during_the_check_never_look_like_a_mismatch(live_merchant):
    # Payments, refunds, sweeps and payouts commit as fast as they can while the check runs over
    # and over. If a check could see half of one, it would freeze an honest merchant.
    headers = live_merchant.key("sk_live")
    stop, errors, commits = threading.Event(), [], []

    def keep_busy(step):
        def loop():
            try:
                while not stop.is_set():
                    step()
                    commits.append(1)
            except Exception as error:  # surfaced below
                errors.append(error)
        return threading.Thread(target=loop, daemon=True)

    def pay_and_refund():
        client = new_client()
        paid = pay(client, headers, 500_000)
        assert refund(client, headers, paid["id"], 1_000).status_code == 201

    def pay_out():
        with session() as db:
            SettlementService(db).settle_processor_receivables()
            SettlementService(db).sweep_all_merchant_balances()
            SettlementService(db).process_due_payouts(ignore_date_check=True)

    threads = [keep_busy(pay_and_refund), keep_busy(pay_and_refund), keep_busy(pay_out)]
    for thread in threads:
        thread.start()
    checks, found = 0, []
    deadline = time.monotonic() + 3
    with session() as db:
        while time.monotonic() < deadline:
            found += ReconciliationService(db).find_mismatches()
            db.rollback()
            checks += 1
    stop.set()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == []
    assert found == [], found[0].detail
    assert checks > 20 and len(commits) > 10, f"too quiet to prove anything: {checks} checks, {len(commits)} commits"
    assert _frozen(live_merchant) == (None, None)
    assert_money_invariants()


# ---------- what a mismatch leads to ----------

@pytest.mark.breaks_the_books
def test_a_live_mismatch_freezes_that_merchant_only_and_emails_every_active_admin(api, mailbox):
    broken, honest = create_merchant(live=True), create_merchant(live=True)
    for each in (broken, honest):
        pay(api, each.key("sk_live"), 500_000)
    for _ in range(3):
        create_admin_headers()
    with session() as db:
        inactive = db.query(User).filter(User.role == UserRole.ADMIN).first()
        inactive.is_active = False
        inactive_email = inactive.email
        db.commit()
    _add_to_wallet(broken, 1)
    mailbox.sent.clear()

    _run()

    assert _sweep() == [honest.id]
    frozen_at, reason = _frozen(broken)
    assert frozen_at is not None
    assert reason == "The wallet's available balance is KES 4,825.01, but the ledger says KES 4,825.00."
    assert _frozen(honest) == (None, None)

    alerts = [message for message in mailbox.sent if "ledger check" in message["subject"]]
    assert len(alerts) == 2 and inactive_email not in {alert["to"] for alert in alerts}, "one per active admin"
    assert alerts[0]["subject"] == "Payouts frozen: the ledger check found 1 mismatch"
    assert f"Test Shop (live): {reason}" in alerts[0]["body"]
    assert "Payouts are frozen for: Test Shop." in alerts[0]["body"]


@pytest.mark.breaks_the_books
def test_a_freeze_only_stops_new_payouts(api, live_merchant):
    headers = live_merchant.key("sk_live")
    first = pay(api, headers, 500_000)
    assert _sweep() == [live_merchant.id]
    pay(api, headers, 500_000)
    _add_to_wallet(live_merchant, 1)
    _run()

    # Payments and refunds go on, and the payout already at the bank arrives
    assert pay(api, headers, 500_000)["status"] == "succeeded"
    assert refund(api, headers, first["id"], 1_000).status_code == 201
    with session() as db:
        assert len(SettlementService(db).process_due_payouts(ignore_date_check=True)) == 1
        assert db.query(Payout).one().status == PayoutStatus.PAID
    assert _sweep() == []


@pytest.mark.breaks_the_books
def test_a_mismatch_in_test_data_is_reported_but_freezes_nothing(api, live_merchant, admin_headers, mailbox):
    pay(api, live_merchant.key("sk_live"), 500_000)
    pay(api, live_merchant.key("sk_test"), 500_000)
    _add_to_wallet(live_merchant, 1, livemode=False)
    mailbox.sent.clear()

    [mismatch] = _run().mismatches

    assert mismatch["livemode"] is False
    assert _frozen(live_merchant) == (None, None)
    [alert] = mailbox.sent
    assert alert["subject"] == "The ledger check found 1 mismatch"
    assert "Test Shop (test)" in alert["body"] and "No payouts were frozen." in alert["body"]
    assert _sweep() == [live_merchant.id], "sandbox numbers held up real money"


@pytest.mark.breaks_the_books
def test_the_freeze_and_the_result_stand_even_if_nobody_can_be_told(api, live_merchant, mailbox, monkeypatch, caplog):
    pay(api, live_merchant.key("sk_live"), 500_000)
    _add_to_wallet(live_merchant, 1)

    with caplog.at_level(logging.ERROR):
        _run()  # there is no admin at all
    assert "reconciliation found 1 mismatches" in caplog.text
    assert "no active admin to send this alert to" in caplog.text
    assert _frozen(live_merchant)[0] is not None

    create_admin_headers()
    monkeypatch.setattr(mailbox, "send", lambda **kwargs: EmailSendResult(success=False, error_message="mail server down"))
    with caplog.at_level(logging.ERROR):
        assert len(_run().mismatches) == 1
    assert "mail server down" in caplog.text


@pytest.mark.breaks_the_books
def test_a_mismatch_that_stays_is_reported_again_and_keeps_its_first_date(api, live_merchant, admin_headers, mailbox):
    pay(api, live_merchant.key("sk_live"), 500_000)
    _add_to_wallet(live_merchant, 1)
    _run()
    first_date, _ = _frozen(live_merchant)
    mailbox.sent.clear()
    _add_to_wallet(live_merchant, 1)

    _run()

    assert _frozen(live_merchant) == (
        first_date, "The wallet's available balance is KES 4,825.02, but the ledger says KES 4,825.00.",
    )
    assert len(mailbox.sent) == 1


# ---------- the sweep's own check ----------

@pytest.mark.breaks_the_books
def test_the_sweep_refuses_a_wrong_balance_even_if_the_nightly_check_never_ran(api, admin_headers, mailbox):
    broken, honest = create_merchant(live=True), create_merchant(live=True)
    for each in (broken, honest):
        pay(api, each.key("sk_live"), 500_000)
    _add_to_wallet(broken, 1_000_000)
    mailbox.sent.clear()

    assert _sweep() == [honest.id]

    assert _frozen(broken)[0] is not None and _frozen(honest) == (None, None)
    with session() as db:
        assert db.query(ReconciliationRun).count() == 1
        assert db.query(Payout).one().merchant_id == honest.id
    assert mailbox.subjects() == ["Payouts frozen: the ledger check found 1 mismatch"]


def test_a_freeze_that_lands_while_a_sweep_is_running_still_counts(api, live_merchant, monkeypatch):
    pay(api, live_merchant.key("sk_live"), 500_000)
    original = SettlementRepository.get_wallets_due_for_payout

    def then_the_merchant_is_frozen(self):
        due = original(self)
        with session() as other, unit_of_work(other):
            MerchantRepository(other).freeze_payouts(live_merchant.id, "found by somebody else")
        return due

    monkeypatch.setattr(SettlementRepository, "get_wallets_due_for_payout", then_the_merchant_is_frozen)

    assert _sweep() == []


# ---------- getting paid again ----------

def test_payouts_are_unfrozen_only_once_the_books_add_up_again(api, live_merchant, admin_headers):
    pay(api, live_merchant.key("sk_live"), 500_000)
    _add_to_wallet(live_merchant, 1)
    _run()
    [listed] = api.get("/api/v1/admin/merchants", params={"payouts_frozen": True}, headers=admin_headers).json()
    assert (listed["id"], listed["payouts_frozen_reason"]) == (str(live_merchant.id), _frozen(live_merchant)[1])

    refused = _unfreeze(api, live_merchant, admin_headers)
    assert refused.status_code == 409
    assert "still don't add up" in refused.json()["detail"] and "KES 4,825.01" in refused.json()["detail"]
    assert _frozen(live_merchant)[0] is not None

    _add_to_wallet(live_merchant, -1)  # somebody corrects the wallet
    assert _sweep() == [], "a corrected wallet is still frozen until an admin says otherwise"
    allowed = _unfreeze(api, live_merchant, admin_headers)
    assert allowed.status_code == 200, allowed.text
    assert (allowed.json()["payouts_frozen_at"], allowed.json()["payouts_frozen_reason"]) == (None, None)

    assert api.get("/api/v1/admin/merchants", params={"payouts_frozen": True}, headers=admin_headers).json() == []
    assert _sweep() == [live_merchant.id]
    assert_money_invariants()


@pytest.mark.breaks_the_books
def test_only_a_merchants_own_live_money_keeps_them_frozen(api, admin_headers):
    fixed, broken = create_merchant(live=True), create_merchant(live=True)
    for each in (fixed, broken):
        pay(api, each.key("sk_live"), 500_000)
        _add_to_wallet(each, 1)
    pay(api, fixed.key("sk_test"), 500_000)
    _add_to_wallet(fixed, 1, livemode=False)
    _run()
    _add_to_wallet(fixed, -1)  # their live money is right again; their test money and the other merchant are not

    assert _unfreeze(api, fixed, admin_headers).status_code == 200
    assert _frozen(broken)[0] is not None


def test_unfreezing_an_unknown_merchant_is_a_404(api, admin_headers):
    response = api.post(
        "/api/v1/admin/merchants/00000000-0000-0000-0000-000000000000/unfreeze-payouts", headers=admin_headers
    )
    assert response.status_code == 404


# ---------- who sees what ----------

def test_the_merchant_sees_that_payouts_are_frozen_but_not_why(api, live_merchant):
    assert api.get("/api/v1/merchants/me", headers=live_merchant.dashboard()).json()["payouts_frozen_at"] is None
    with session() as db, unit_of_work(db):
        MerchantRepository(db).freeze_payouts(live_merchant.id, "internal details")

    mine = api.get("/api/v1/merchants/me", headers=live_merchant.dashboard()).json()

    assert mine["payouts_frozen_at"] is not None
    assert "payouts_frozen_reason" not in mine and "internal details" not in str(mine)


def test_the_checks_are_for_admins_only(api, live_merchant):
    owner = live_merchant.dashboard()
    assert api.get(RUNS, headers=owner).status_code == 403
    assert api.post(RUNS, headers=owner).status_code == 403
    assert _unfreeze(api, live_merchant, owner).status_code == 403
    assert api.get(RUNS).status_code in (401, 403)  # not logged in at all


@pytest.mark.breaks_the_books
def test_an_admin_can_check_now_and_look_back(api, live_merchant, admin_headers):
    pay(api, live_merchant.key("sk_live"), 500_000)
    clean = api.post(RUNS, headers=admin_headers)
    assert clean.status_code == 201 and clean.json()["mismatches"] == []

    _add_to_wallet(live_merchant, 1)
    broken = api.post(RUNS, headers=admin_headers).json()
    assert broken["mismatches"] == [{
        "check": "wallet", "merchant_id": str(live_merchant.id), "business_name": "Test Shop", "livemode": True,
        "currency": "KES", "reference_id": None,
        "detail": "The wallet's available balance is KES 4,825.01, but the ledger says KES 4,825.00.",
    }]

    assert [run["id"] for run in api.get(RUNS, headers=admin_headers).json()] == [broken["id"], clean.json()["id"]]


# ---------- the nightly jobs ----------

def test_the_night_runs_in_an_order_that_stops_a_wrong_payout():
    def time_of(task: str) -> timedelta:
        [schedule] = [entry["schedule"] for entry in celery_app.conf.beat_schedule.values() if entry["task"].endswith(task)]
        [hour], [minute] = schedule.hour, schedule.minute
        return timedelta(hours=hour, minutes=minute)

    deposit, check, sweep = map(
        time_of, ("settle_processor_receivables_task", "reconcile_ledger_task", "sweep_merchant_balances_task")
    )
    assert deposit < check < sweep


def test_the_nightly_tasks_do_their_job(api, merchant):
    pay(api, merchant.key("sk_test"), 500_000)
    assert settle_processor_receivables_task() == {"settled_count": 1}
    assert reconcile_ledger_task() == {"mismatch_count": 0}


def test_a_long_alert_says_how_much_it_leaves_out():
    subject, body = build_ledger_mismatch_alert([f"problem {n}" for n in range(ALERT_PROBLEM_LIMIT + 5)], [])
    assert subject == "The ledger check found 25 mismatches"
    assert "problem 19" in body and "problem 20" not in body and "- and 5 more" in body
