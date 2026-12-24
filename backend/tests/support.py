"""
Shared helpers for the test suite: merchant/admin factories, HTTP helpers for the payment
flow, a way to fire requests at the same instant, and the money invariants every test
ends with.
"""

import threading
import time
import uuid
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from pathlib import Path

from app.core.database import SessionLocal
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models.identity import User, UserRole
from app.models.ledger import LedgerAccountType, LedgerEntry, LedgerEntryDirection, LedgerEntryType, WalletBalance
from app.models.merchant import KycStatus
from app.models.payment import PaymentIntent, PaymentIntentStatus
from app.models.refund import Refund, RefundStatus
from app.models.settlement import Payout, PayoutStatus
from app.repositories.merchant_repository import MerchantRepository
from app.schemas.merchant import MerchantCreateRequest
from app.services.merchant_service import MerchantService
from app.services.reconciliation_service import ReconciliationService

BACKEND_DIR = Path(__file__).resolve().parent.parent

TEST_CARD = {"card_number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvv": "123"}

_password_hash = None


def known_bug(fixed_by: str, summary: str):
    """
    Marks a test that reproduces a known bug from the review. It is expected to fail with an
    AssertionError until the fix lands; strict=True then turns the unexpected pass into a
    failure, which is the signal to delete this marker. Any other exception (a broken test,
    a crash) still fails normally instead of hiding behind the xfail.
    """
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"known bug, fix planned in {fixed_by}: {summary}")


def new_client(raise_server_exceptions: bool = True) -> TestClient:
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def session():
    """`with session() as db:` for a database session of its own, like a request or a Celery task has."""
    return closing(SessionLocal())


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ---------- factories ----------

@dataclass
class TestMerchant:
    __test__ = False  # not a test class, despite the name

    id: uuid.UUID
    email: str
    keys: dict[str, str] = field(default_factory=dict)  # "sk_test" -> raw key, etc.
    owner_token: str = ""  # dashboard (JWT) login of the merchant's owner

    def key(self, name: str) -> dict:
        return bearer(self.keys[name])

    def dashboard(self) -> dict:
        return bearer(self.owner_token)


def _create_user(db, role: UserRole, email: str) -> User:
    global _password_hash
    if _password_hash is None:
        _password_hash = hash_password("correct-horse-battery-staple")
    user = User(email=email, hashed_password=_password_hash, full_name="Test User", role=role, is_email_verified=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def create_merchant(live: bool = False) -> TestMerchant:
    """A merchant with a fresh test key pair, plus a live pair if live=True (KYC approved)."""
    db = SessionLocal()
    try:
        email = f"owner-{uuid.uuid4().hex[:8]}@example.com"
        user = _create_user(db, UserRole.MERCHANT_OWNER, email)
        service = MerchantService(db)
        merchant = service.create_merchant_for_user(
            user, MerchantCreateRequest(business_name="Test Shop", business_email=email, country="KE", default_currency="KES")
        )
        # The keys issued at creation are not returned, so regenerate to get the raw values
        issued = service.regenerate_test_keys(merchant.id)
        if live:
            MerchantRepository(db).update_kyc_status(merchant, KycStatus.APPROVED)
            issued += service.issue_live_keys_if_approved(merchant.id)
        keys = {k.raw_key[:7]: k.raw_key for k in issued}
        owner_token = create_access_token(str(user.id), UserRole.MERCHANT_OWNER.value, str(merchant.id))
        return TestMerchant(id=merchant.id, email=email, keys=keys, owner_token=owner_token)
    finally:
        db.close()


def create_admin_headers() -> dict:
    db = SessionLocal()
    try:
        admin = _create_user(db, UserRole.ADMIN, f"admin-{uuid.uuid4().hex[:8]}@example.com")
        return bearer(create_access_token(str(admin.id), UserRole.ADMIN.value))
    finally:
        db.close()


# ---------- payment flow over HTTP (secret-key routes unless noted) ----------

def create_intent(client: TestClient, headers: dict, amount_minor: int, **extra):
    body = {"amount_minor": amount_minor, "currency": "kes", "description": "test order", **extra}
    return client.post("/api/v1/payments/payment-intents", json=body, headers=headers)


def tokenize(client: TestClient, headers: dict) -> str:
    response = client.post("/api/v1/payments/payment-methods", json=TEST_CARD, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def confirm(client: TestClient, headers: dict, intent_id: str, payment_method_id: str):
    return client.post(
        f"/api/v1/payments/payment-intents/{intent_id}/confirm",
        json={"payment_method_id": payment_method_id},
        headers=headers,
    )


def pay(client: TestClient, headers: dict, amount_minor: int) -> dict:
    """Create, tokenize and confirm in one go. Returns the confirmed intent as JSON."""
    created = create_intent(client, headers, amount_minor)
    assert created.status_code == 201, created.text
    confirmed = confirm(client, headers, created.json()["id"], tokenize(client, headers))
    assert confirmed.status_code == 200, confirmed.text
    return confirmed.json()


def refund(client: TestClient, headers: dict, intent_id: str, amount_minor: int | None = None):
    body = {} if amount_minor is None else {"amount_minor": amount_minor}
    return client.post(f"/api/v1/payments/payment-intents/{intent_id}/refunds", json=body, headers=headers)


# ---------- concurrency ----------

def run_concurrently(*fns, timeout: float = 30):
    """
    Runs each function in its own thread, released at the same instant by a barrier.
    Returns their results in order. Re-raises the first exception a function raised.
    """
    barrier = threading.Barrier(len(fns))
    results: list = [None] * len(fns)
    errors: list = [None] * len(fns)

    def runner(index, fn):
        barrier.wait()
        try:
            results[index] = fn()
        except BaseException as exc:  # surfaced below, in the test's own thread
            errors[index] = exc

    threads = [threading.Thread(target=runner, args=(i, fn), daemon=True) for i, fn in enumerate(fns)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout)
    if any(thread.is_alive() for thread in threads):
        raise RuntimeError(f"concurrent calls still running after {timeout}s, likely a deadlock")
    for exc in errors:
        if exc is not None:
            raise exc
    return results


def slow_down(monkeypatch, owner, method_name: str, seconds: float = 0.3):
    """
    Makes owner.method_name sleep after it returns. Used to hold a race window open so
    concurrency bugs reproduce every run instead of occasionally. Patches an internal
    method, so if a refactor renames it, point this at the new equivalent step.
    """
    original = getattr(owner, method_name)

    def slowed(*args, **kwargs):
        result = original(*args, **kwargs)
        time.sleep(seconds)
        return result

    monkeypatch.setattr(owner, method_name, slowed)


# ---------- invariants ----------

def assert_books_add_up():
    """The reconciliation that runs every night finds nothing wrong. conftest calls this after every test."""
    db = SessionLocal()
    try:
        mismatches = ReconciliationService(db).find_mismatches()
    finally:
        db.close()
    assert not mismatches, "the ledger doesn't reconcile:\n  " + "\n  ".join(m.detail for m in mismatches)


def assert_money_invariants():
    """
    Checks, from committed data only, the rules that must hold whatever happened. Overlaps with
    the reconciliation on purpose, but shares no code with it, so a mistake in one shows up in
    the other:
      1. every ledger transaction group balances (debits == credits)
      2. a succeeded payment has exactly one payment posting; any other status has none
      3. refunds never exceed the payment they refund
      4. one wallet per merchant+currency+mode, and its balance equals what the ledger
         says the merchant is owed in that mode (merchant_payable credits minus debits)
      5. test and live money never mix: every leg of a ledger group, and every refund,
         payout and ledger posting, is in the mode of the payment or wallet it belongs to
      6. payouts_in_transit holds exactly the payouts still in transit, and a wallet's settled
         total is every payout that didn't fail
    """
    db = SessionLocal()
    try:
        problems: list[str] = []
        entries = db.query(LedgerEntry).all()

        totals = defaultdict(lambda: [0, 0])
        group_modes = defaultdict(set)
        for e in entries:
            totals[e.transaction_group_id][0 if e.direction == LedgerEntryDirection.DEBIT else 1] += e.amount_minor
            group_modes[e.transaction_group_id].add(e.livemode)
        for group_id, (debits, credits) in totals.items():
            if debits != credits:
                problems.append(f"ledger group {group_id} is unbalanced: debits {debits} != credits {credits}")
            if len(group_modes[group_id]) > 1:
                problems.append(f"ledger group {group_id} mixes test and live entries")

        intents = {intent.id: intent for intent in db.query(PaymentIntent).all()}

        refunded = defaultdict(int)
        for r in db.query(Refund).all():
            if r.status == RefundStatus.SUCCEEDED:
                refunded[r.payment_intent_id] += r.amount_minor
            if r.livemode != intents[r.payment_intent_id].livemode:
                problems.append(f"refund {r.id} is not in the mode of the payment it refunds")

        for e in entries:
            intent = intents.get(e.reference_id)
            if intent is not None and e.livemode != intent.livemode:
                problems.append(f"ledger entry {e.id} ({e.entry_type.value}) is not in the mode of its payment")

        on_its_way = defaultdict(int)
        for e in entries:
            if e.account_type == LedgerAccountType.PAYOUTS_IN_TRANSIT:
                on_its_way[e.reference_id] += e.amount_minor if e.direction == LedgerEntryDirection.CREDIT else -e.amount_minor

        paid_out = defaultdict(int)
        for payout in db.query(Payout).all():
            if payout.livemode is not True:
                problems.append(f"payout {payout.id} pays out test-mode money")
            if payout.status != PayoutStatus.FAILED:
                paid_out[(payout.merchant_id, payout.currency, payout.livemode)] += payout.amount_minor
            expected = payout.amount_minor if payout.status == PayoutStatus.IN_TRANSIT else 0
            if on_its_way.pop(payout.id, 0) != expected:
                problems.append(f"payout {payout.id} is {payout.status.value}, but the ledger doesn't have {expected} in transit for it")
        for reference_id, amount in on_its_way.items():
            if amount:
                problems.append(f"the ledger has {amount} in transit for {reference_id}, which is not a payout")

        for intent in intents.values():
            postings = {
                e.transaction_group_id
                for e in entries
                if e.reference_id == intent.id and e.entry_type == LedgerEntryType.PAYMENT_SETTLEMENT
            }
            expected = 1 if intent.status == PaymentIntentStatus.SUCCEEDED else 0
            if len(postings) != expected:
                problems.append(
                    f"intent {intent.id} ({intent.amount_minor} {intent.currency}, status {intent.status.value}) "
                    f"has {len(postings)} payment postings, expected {expected}"
                )
            if refunded[intent.id] > intent.amount_minor:
                problems.append(f"intent {intent.id} refunded {refunded[intent.id]} of only {intent.amount_minor}")

        owed = defaultdict(int)
        for e in entries:
            if e.account_type == LedgerAccountType.MERCHANT_PAYABLE:
                owed[(e.merchant_id, e.currency, e.livemode)] += e.amount_minor if e.direction == LedgerEntryDirection.CREDIT else -e.amount_minor

        def describe(key):
            merchant_id, currency, livemode = key
            return f"merchant {merchant_id} in {currency} ({'live' if livemode else 'test'})"

        seen = set()
        for wallet in db.query(WalletBalance).all():
            key = (wallet.merchant_id, wallet.currency, wallet.livemode)
            if key in seen:
                problems.append(f"duplicate wallet for {describe(key)}")
            seen.add(key)
            if wallet.available_balance_minor != owed.get(key, 0):
                problems.append(
                    f"wallet for {describe(key)} shows {wallet.available_balance_minor}, "
                    f"but the ledger says the merchant is owed {owed.get(key, 0)}"
                )
            if wallet.total_settled_minor != paid_out.get(key, 0):
                problems.append(
                    f"wallet for {describe(key)} shows {wallet.total_settled_minor} paid out, "
                    f"but its payouts add up to {paid_out.get(key, 0)}"
                )
        for key, amount in owed.items():
            if key not in seen and amount != 0:
                problems.append(f"ledger says {describe(key)} is owed {amount} but there is no wallet")

        assert not problems, "money invariants violated:\n  " + "\n  ".join(problems)
    finally:
        db.close()


# ---------- migrations ----------

def alembic_config() -> AlembicConfig:
    config = AlembicConfig()  # no ini file: keeps alembic from reconfiguring pytest's logging
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return config


MIGRATIONS = ScriptDirectory.from_config(alembic_config())
MIGRATIONS_HEAD = MIGRATIONS.get_current_head()


def migrate(action: str, revision: str):
    """migrate("downgrade", "<revision>") or migrate("upgrade", "head") on the test database."""
    getattr(alembic_command, action)(alembic_config(), revision)
