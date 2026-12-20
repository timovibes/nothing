"""widen money columns to bigint, and let the database refuse duplicate intents, duplicate
wallets and non-positive amounts

Revision ID: b4d81f6e0a92
Revises: 7c3e9a51d2b4
Create Date: 2026-12-21 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b4d81f6e0a92"
down_revision: Union[str, None] = "7c3e9a51d2b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# int4 tops out at 2,147,483,647 minor units: KES 21.4 million in one payment, or one busy
# merchant's balance. bigint goes to 9.2 quintillion.
MONEY_COLUMNS = [
    ("payment_intents", "amount_minor"),
    ("refunds", "amount_minor"),
    ("payouts", "amount_minor"),
    ("ledger_entries", "amount_minor"),
    ("wallet_balances", "available_balance_minor"),
    ("wallet_balances", "total_settled_minor"),
]

POSITIVE_AMOUNTS = ["payment_intents", "refunds", "payouts", "ledger_entries"]


def upgrade() -> None:
    # Adding the constraints fails, rolling back the whole migration, if existing rows already
    # break them. Say which rule, instead of leaving a bare constraint error.
    bind = op.get_bind()
    checks = {
        "duplicate idempotency keys on payment_intents": (
            "SELECT count(*) FROM (SELECT 1 FROM payment_intents WHERE idempotency_key IS NOT NULL "
            "GROUP BY merchant_id, idempotency_key HAVING count(*) > 1) d"
        ),
        "duplicate wallets per merchant and currency": (
            "SELECT count(*) FROM (SELECT 1 FROM wallet_balances GROUP BY merchant_id, currency HAVING count(*) > 1) d"
        ),
        **{f"non-positive amounts in {table}": f"SELECT count(*) FROM {table} WHERE amount_minor <= 0" for table in POSITIVE_AMOUNTS},
        "negative total_settled_minor in wallet_balances": "SELECT count(*) FROM wallet_balances WHERE total_settled_minor < 0",
    }
    problems = [f"{name}: {count}" for name, sql in checks.items() if (count := bind.execute(sa.text(sql)).scalar())]
    if problems:
        raise RuntimeError("fix these rows before upgrading: " + "; ".join(problems))

    for table, column in MONEY_COLUMNS:
        op.alter_column(table, column, type_=sa.BigInteger(), existing_type=sa.Integer(), existing_nullable=False)

    # The unique key also serves the idempotency lookup, so the single-column index goes
    op.drop_index("ix_payment_intents_idempotency_key", table_name="payment_intents")
    op.create_unique_constraint(
        "uq_payment_intents_merchant_idempotency_key", "payment_intents", ["merchant_id", "idempotency_key"]
    )
    op.create_unique_constraint("uq_wallet_balances_merchant_currency", "wallet_balances", ["merchant_id", "currency"])

    for table in POSITIVE_AMOUNTS:
        op.create_check_constraint(f"ck_{table}_amount_positive", table, "amount_minor > 0")
    op.create_check_constraint("ck_wallet_balances_total_settled_not_negative", "wallet_balances", "total_settled_minor >= 0")


def downgrade() -> None:
    op.drop_constraint("ck_wallet_balances_total_settled_not_negative", "wallet_balances", type_="check")
    for table in reversed(POSITIVE_AMOUNTS):
        op.drop_constraint(f"ck_{table}_amount_positive", table, type_="check")

    op.drop_constraint("uq_wallet_balances_merchant_currency", "wallet_balances", type_="unique")
    op.drop_constraint("uq_payment_intents_merchant_idempotency_key", "payment_intents", type_="unique")
    op.create_index("ix_payment_intents_idempotency_key", "payment_intents", ["idempotency_key"], unique=False)

    # Fails if any value no longer fits in int4, which is the right outcome: narrowing would lose money
    for table, column in reversed(MONEY_COLUMNS):
        op.alter_column(table, column, type_=sa.Integer(), existing_type=sa.BigInteger(), existing_nullable=False)
