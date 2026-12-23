"""ledger accounts for processor receivables and payouts in transit, reconciliation runs and the payout freeze

Revision ID: f18b6d2c7a45
Revises: e7a3c51b9d24
Create Date: 2026-12-24 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "f18b6d2c7a45"
down_revision: Union[str, None] = "e7a3c51b9d24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACCOUNTS_BEFORE = ("PLATFORM_CASH", "MERCHANT_PAYABLE", "PLATFORM_REVENUE")
ACCOUNTS_AFTER = ("PROCESSOR_RECEIVABLE", "PLATFORM_CASH", "MERCHANT_PAYABLE", "PAYOUTS_IN_TRANSIT", "PLATFORM_REVENUE")
ENTRY_TYPES_BEFORE = ("PAYMENT_SETTLEMENT", "REFUND", "PAYOUT", "ADJUSTMENT")
ENTRY_TYPES_AFTER = ("PAYMENT_SETTLEMENT", "REFUND", "PROCESSOR_SETTLEMENT", "PAYOUT", "ADJUSTMENT")


def _set_enum_values(accounts: Sequence[str], entry_types: Sequence[str]) -> None:
    """
    Replaces both enums with ones that have exactly these values. ALTER TYPE ... ADD VALUE is
    shorter, but Postgres can't use a new value in the transaction that adds it, and can never
    take one away again, so there would be no way back.
    """
    enums = {"ledgeraccounttype": accounts, "ledgerentrytype": entry_types}
    for name, values in enums.items():
        op.execute(f"ALTER TYPE {name} RENAME TO {name}_old")
        op.execute(f"CREATE TYPE {name} AS ENUM ({', '.join(repr(value) for value in values)})")
    # Both columns in one statement, so the table is only rewritten once
    op.execute("""
        ALTER TABLE ledger_entries
            ALTER COLUMN account_type TYPE ledgeraccounttype USING account_type::text::ledgeraccounttype,
            ALTER COLUMN entry_type TYPE ledgerentrytype USING entry_type::text::ledgerentrytype
    """)
    for name in enums:
        op.execute(f"DROP TYPE {name}_old")


def upgrade() -> None:
    _set_enum_values(ACCOUNTS_AFTER, ENTRY_TYPES_AFTER)

    # Until now a payment counted as cash at once, and a payout as gone the moment it was sent.
    # Old payments stay that way: the processor has long since paid them. But a payout still on
    # its way will credit platform_cash when it arrives, so until then the credit it already made
    # belongs in payouts_in_transit, or the money would leave twice.
    op.execute("""
        UPDATE ledger_entries le SET account_type = 'PAYOUTS_IN_TRANSIT'
        FROM payouts p
        WHERE p.status = 'IN_TRANSIT' AND le.transaction_group_id = p.ledger_transaction_group_id
          AND le.account_type = 'PLATFORM_CASH'
    """)
    # Payout entries now say which payout they belong to; reconciliation matches on it
    op.execute("""
        UPDATE ledger_entries le SET reference_id = p.id
        FROM payouts p WHERE le.transaction_group_id = p.ledger_transaction_group_id
    """)

    op.add_column("merchants", sa.Column("payouts_frozen_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("merchants", sa.Column("payouts_frozen_reason", sa.String(length=500), nullable=True))
    op.create_table(
        "reconciliation_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("wallets_checked", sa.Integer(), nullable=False),
        sa.Column("transactions_checked", sa.Integer(), nullable=False),
        sa.Column("mismatches", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_reconciliation_runs_created_at", "reconciliation_runs", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_reconciliation_runs_created_at", table_name="reconciliation_runs")
    op.drop_table("reconciliation_runs")
    op.drop_column("merchants", "payouts_frozen_reason")
    op.drop_column("merchants", "payouts_frozen_at")

    # Payouts never failed before this revision, and c9e27a4f13d8 counts every PAYOUT debit as
    # paid out. A failed payout's entries cancel out, so keep them, but not as a payout.
    op.execute("""
        UPDATE ledger_entries le SET entry_type = 'ADJUSTMENT'
        FROM payouts p WHERE p.status = 'FAILED' AND le.reference_id = p.id AND le.entry_type = 'PAYOUT'
    """)
    op.execute("UPDATE ledger_entries SET reference_id = NULL WHERE entry_type = 'PAYOUT'")

    # Back to cash the moment a payment succeeds, and gone the moment a payout is sent
    op.execute("""
        UPDATE ledger_entries SET account_type = 'PLATFORM_CASH'
        WHERE account_type IN ('PROCESSOR_RECEIVABLE', 'PAYOUTS_IN_TRANSIT')
    """)
    # That leaves the processor's deposits, and payouts arriving, as cash moving to cash: nothing
    op.execute("""
        DELETE FROM ledger_entries WHERE transaction_group_id IN (
            SELECT transaction_group_id FROM ledger_entries
            GROUP BY transaction_group_id HAVING bool_and(account_type = 'PLATFORM_CASH')
        )
    """)
    _set_enum_values(ACCOUNTS_BEFORE, ENTRY_TYPES_BEFORE)
