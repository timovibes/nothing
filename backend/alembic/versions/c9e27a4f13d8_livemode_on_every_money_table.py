"""livemode on every money table, and separate test and live wallets

Revision ID: c9e27a4f13d8
Revises: b4d81f6e0a92
Create Date: 2026-12-22 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c9e27a4f13d8"
down_revision: Union[str, None] = "b4d81f6e0a92"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ["payment_intents", "payment_methods", "ledger_entries", "wallet_balances", "refunds", "payouts", "webhook_events"]

# merchant_payable is what the platform owes the merchant: credits add, debits subtract.
# Settled is everything paid out of it. Same rules as tests/support.py's money invariants.
WALLET_FROM_LEDGER = """
    SELECT merchant_id, currency, livemode,
           SUM(CASE WHEN direction = 'CREDIT' THEN amount_minor ELSE -amount_minor END) AS available,
           SUM(CASE WHEN direction = 'DEBIT' AND entry_type = 'PAYOUT' THEN amount_minor ELSE 0 END) AS settled
    FROM ledger_entries
    WHERE account_type = 'MERCHANT_PAYABLE'
    GROUP BY merchant_id, currency, livemode
"""


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("livemode", sa.Boolean(), nullable=False, server_default=sa.false()))

    # Each row takes its mode from the payment intent it belongs to, where it has one. Rows
    # with no intent (payout sweeps, which until now swept test and live money together) stay
    # test: that history can't be split, and so far it is all sandbox data anyway.
    op.execute("UPDATE payment_intents SET livemode = (is_live_mode = 'live')")
    op.execute("""
        UPDATE payment_methods pm SET livemode = TRUE
        WHERE EXISTS (SELECT 1 FROM payment_intents pi WHERE pi.payment_method_id = pm.id AND pi.livemode)
    """)
    op.execute("UPDATE refunds r SET livemode = pi.livemode FROM payment_intents pi WHERE pi.id = r.payment_intent_id")
    op.execute("""
        UPDATE ledger_entries le SET livemode = pi.livemode
        FROM payment_intents pi WHERE pi.id = le.reference_id AND le.entry_type IN ('PAYMENT_SETTLEMENT', 'REFUND')
    """)
    op.execute("""
        UPDATE webhook_events we SET livemode = pi.livemode
        FROM payment_intents pi WHERE pi.id::text = we.payload ->> 'payment_intent_id'
    """)

    # A payout sweep before this revision paid test and live money out together, and its ledger
    # legs (now marked test, above) can't say how much of each. If a merchant has both live
    # payments and such a payout, the rebuilt live wallet would still hold money that already
    # went to the bank, and the next sweep would pay it again. Stop rather than guess.
    mixed = op.get_bind().execute(sa.text("""
        SELECT DISTINCT p.merchant_id, p.currency FROM ledger_entries p
        WHERE p.entry_type = 'PAYOUT' AND EXISTS (
            SELECT 1 FROM ledger_entries l
            WHERE l.livemode AND l.merchant_id = p.merchant_id AND l.currency = p.currency
        )
    """)).all()
    if mixed:
        raise RuntimeError(
            "Cannot split these wallets into test and live: they have live payments and a payout "
            "that swept test and live money together. Settle them by hand first. "
            f"(merchant, currency): {[(str(m), c) for m, c in mixed]}"
        )

    # One wallet per merchant, currency and mode, rebuilt from the ledger
    op.drop_constraint("uq_wallet_balances_merchant_currency", "wallet_balances", type_="unique")
    # Existing wallets become the test wallets
    op.execute(f"""
        WITH l AS ({WALLET_FROM_LEDGER})
        UPDATE wallet_balances w SET
            available_balance_minor = COALESCE((SELECT l.available FROM l WHERE l.merchant_id = w.merchant_id
                                                AND l.currency = w.currency AND NOT l.livemode), 0),
            total_settled_minor = COALESCE((SELECT l.settled FROM l WHERE l.merchant_id = w.merchant_id
                                            AND l.currency = w.currency AND NOT l.livemode), 0)
    """)
    op.execute(f"""
        INSERT INTO wallet_balances (id, merchant_id, currency, livemode, available_balance_minor, total_settled_minor)
        SELECT gen_random_uuid(), merchant_id, currency, TRUE, available, settled
        FROM ({WALLET_FROM_LEDGER}) l WHERE l.livemode
    """)
    op.create_unique_constraint(
        "uq_wallet_balances_merchant_currency_mode", "wallet_balances", ["merchant_id", "currency", "livemode"]
    )

    # Idempotency keys are per mode: a test integration reusing a key can't collide with live
    op.drop_constraint("uq_payment_intents_merchant_idempotency_key", "payment_intents", type_="unique")
    op.create_unique_constraint(
        "uq_payment_intents_merchant_mode_idempotency_key",
        "payment_intents",
        ["merchant_id", "livemode", "idempotency_key"],
    )
    op.drop_column("payment_intents", "is_live_mode")

    # The application must always say which mode a row is in; no silent default
    for table in TABLES:
        op.alter_column(table, "livemode", server_default=None)


def downgrade() -> None:
    op.add_column(
        "payment_intents",
        sa.Column("is_live_mode", sa.String(length=10), nullable=False, server_default="test"),
    )
    op.execute("UPDATE payment_intents SET is_live_mode = CASE WHEN livemode THEN 'live' ELSE 'test' END")
    op.alter_column("payment_intents", "is_live_mode", server_default=None)
    op.drop_constraint("uq_payment_intents_merchant_mode_idempotency_key", "payment_intents", type_="unique")
    op.create_unique_constraint(
        "uq_payment_intents_merchant_idempotency_key", "payment_intents", ["merchant_id", "idempotency_key"]
    )

    # Back to one wallet per merchant and currency: fold each live wallet into its test one
    op.drop_constraint("uq_wallet_balances_merchant_currency_mode", "wallet_balances", type_="unique")
    op.execute("""
        INSERT INTO wallet_balances (id, merchant_id, currency, livemode, available_balance_minor, total_settled_minor)
        SELECT gen_random_uuid(), merchant_id, currency, FALSE, 0, 0 FROM wallet_balances live
        WHERE live.livemode AND NOT EXISTS (
            SELECT 1 FROM wallet_balances t
            WHERE t.merchant_id = live.merchant_id AND t.currency = live.currency AND NOT t.livemode
        )
    """)
    op.execute("""
        UPDATE wallet_balances t
        SET available_balance_minor = t.available_balance_minor + live.available_balance_minor,
            total_settled_minor = t.total_settled_minor + live.total_settled_minor
        FROM wallet_balances live
        WHERE NOT t.livemode AND live.livemode AND live.merchant_id = t.merchant_id AND live.currency = t.currency
    """)
    op.execute("DELETE FROM wallet_balances WHERE livemode")
    op.create_unique_constraint("uq_wallet_balances_merchant_currency", "wallet_balances", ["merchant_id", "currency"])

    for table in reversed(TABLES):
        op.drop_column(table, "livemode")
