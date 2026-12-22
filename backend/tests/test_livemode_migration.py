"""
The PR 1.4 migration (c9e27a4f13d8) on real data: it gives each row the mode of its payment,
rebuilds one wallet per mode from the ledger, and refuses to guess when an old payout swept
test and live money together.

These tests move the shared test database back one revision and always put it back at head.
"""

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import text

from app.core.database import SessionLocal, engine
from app.services.settlement_service import SettlementService
from tests.conftest import BACKEND_DIR
from tests.support import assert_money_invariants, pay, refund

PREVIOUS = "b4d81f6e0a92"


def _alembic(action: str, revision: str):
    config = AlembicConfig()
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    getattr(alembic_command, action)(config, revision)


def _snapshot() -> dict:
    with engine.connect() as conn:
        return {
            "intents": set(conn.execute(text("SELECT id, livemode FROM payment_intents")).all()),
            "used_cards": set(conn.execute(text(
                "SELECT pm.id, pm.livemode FROM payment_methods pm JOIN payment_intents pi ON pi.payment_method_id = pm.id"
            )).all()),
            "refunds": set(conn.execute(text("SELECT id, livemode FROM refunds")).all()),
            "ledger": set(conn.execute(text("SELECT id, livemode FROM ledger_entries")).all()),
            "events": set(conn.execute(text("SELECT id, livemode FROM webhook_events")).all()),
            "wallets": set(conn.execute(text(
                "SELECT merchant_id, currency, livemode, available_balance_minor, total_settled_minor FROM wallet_balances"
            )).all()),
        }


@pytest.fixture
def back_to_head():
    yield
    engine.dispose()  # no pooled connection may hold a lock the migration needs
    with engine.begin() as conn:
        at = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    if at != "c9e27a4f13d8":
        with engine.begin() as conn:  # a failed upgrade leaves old-schema rows; clear them first
            tables = conn.execute(text(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            )).scalars().all()
            conn.execute(text("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " CASCADE"))
        _alembic("upgrade", "head")


def test_downgrade_then_upgrade_keeps_every_rows_mode_and_rebuilds_both_wallets(api, live_merchant, back_to_head):
    live = pay(api, live_merchant.key("sk_live"), 500_000)
    test = pay(api, live_merchant.key("sk_test"), 300_000)
    assert refund(api, live_merchant.key("sk_live"), live["id"], 20_000).status_code == 201
    assert refund(api, live_merchant.key("sk_test"), test["id"], 5_000).status_code == 201
    before = _snapshot()
    assert {row.livemode for row in before["wallets"]} == {True, False}

    engine.dispose()
    _alembic("downgrade", PREVIOUS)
    with engine.connect() as conn:
        folded = conn.execute(text("SELECT available_balance_minor FROM wallet_balances")).scalars().all()
    assert folded == [(482_500 - 20_000) + (288_300 - 5_000)], "the old single wallet should hold both modes"

    _alembic("upgrade", "head")

    assert _snapshot() == before
    assert_money_invariants()


def test_upgrade_refuses_a_payout_that_swept_test_and_live_money_together(api, live_merchant, back_to_head):
    pay(api, live_merchant.key("sk_live"), 500_000)
    db = SessionLocal()
    try:
        SettlementService(db).sweep_all_merchant_balances()
    finally:
        db.close()

    # After the downgrade the payout's ledger legs no longer say which mode they paid out,
    # exactly like a payout made before PR 1.4
    engine.dispose()
    _alembic("downgrade", PREVIOUS)
    with pytest.raises(RuntimeError, match="Cannot split these wallets"):
        _alembic("upgrade", "head")
