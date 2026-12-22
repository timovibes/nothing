"""currencies, pricing plans, and the fee and processor reference on each payment

Revision ID: e7a3c51b9d24
Revises: c9e27a4f13d8
Create Date: 2026-12-22 12:00:00.000000

"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "e7a3c51b9d24"
down_revision: Union[str, None] = "c9e27a4f13d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# code, name, decimal places, min charge, max charge (minor units), default fee: basis points, fixed (minor units).
# Each minimum is above the default fee on it, so a payment at the minimum still pays the merchant something.
CURRENCIES = [
    ("KES", "Kenyan Shilling", 2, 5_000, 9_999_999_999, 290, 3_000),
    ("USD", "US Dollar", 2, 50, 9_999_999_999, 290, 30),
    ("EUR", "Euro", 2, 50, 9_999_999_999, 290, 25),
    ("GBP", "Pound Sterling", 2, 30, 9_999_999_999, 290, 20),
    ("NGN", "Nigerian Naira", 2, 20_000, 9_999_999_999, 150, 10_000),
    ("UGX", "Ugandan Shilling", 0, 1_000, 99_999_999, 290, 500),
    ("JPY", "Japanese Yen", 0, 50, 99_999_999, 360, 0),
    ("KWD", "Kuwaiti Dinar", 3, 250, 99_999_999_999, 290, 50),
]


def upgrade() -> None:
    # Every currency already in use must be one we know, or the foreign keys below can't be added
    known = {row[0] for row in CURRENCIES}
    in_use = op.get_bind().execute(sa.text(
        "SELECT currency FROM payment_intents UNION SELECT default_currency FROM merchants"
    )).scalars().all()
    unknown = sorted(set(in_use) - known)
    if unknown:
        raise RuntimeError(f"Payments or merchants use currencies this migration doesn't seed: {unknown}. Add them to CURRENCIES first.")

    currencies = op.create_table(
        "currencies",
        sa.Column("code", sa.String(length=3), primary_key=True),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("decimal_places", sa.SmallInteger(), nullable=False),
        sa.Column("min_charge_minor", sa.BigInteger(), nullable=False),
        sa.Column("max_charge_minor", sa.BigInteger(), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False),
        sa.CheckConstraint("code ~ '^[A-Z]{3}$'", name="ck_currencies_code_iso"),
        sa.CheckConstraint("decimal_places BETWEEN 0 AND 4", name="ck_currencies_decimal_places"),
        sa.CheckConstraint("min_charge_minor > 0 AND max_charge_minor >= min_charge_minor", name="ck_currencies_charge_range"),
    )
    pricing_plans = op.create_table(
        "pricing_plans",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("merchant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("merchants.id"), nullable=True),
        sa.Column("currency", sa.String(length=3), sa.ForeignKey("currencies.code"), nullable=False),
        sa.Column("percentage_bps", sa.Integer(), nullable=False),
        sa.Column("fixed_fee_minor", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("percentage_bps BETWEEN 0 AND 10000", name="ck_pricing_plans_percentage_bps"),
        sa.CheckConstraint("fixed_fee_minor >= 0", name="ck_pricing_plans_fixed_fee"),
    )
    op.create_index(
        "uq_pricing_plans_default_currency", "pricing_plans", ["currency"], unique=True,
        postgresql_where=sa.text("merchant_id IS NULL"),
    )
    op.create_index(
        "uq_pricing_plans_merchant_currency", "pricing_plans", ["merchant_id", "currency"], unique=True,
        postgresql_where=sa.text("merchant_id IS NOT NULL"),
    )

    op.bulk_insert(currencies, [
        {"code": code, "name": name, "decimal_places": places, "min_charge_minor": low, "max_charge_minor": high, "is_enabled": True}
        for code, name, places, low, high, _, _ in CURRENCIES
    ])
    op.bulk_insert(pricing_plans, [
        {"id": uuid.uuid4(), "merchant_id": None, "currency": code, "percentage_bps": bps, "fixed_fee_minor": fixed}
        for code, *_, bps, fixed in CURRENCIES
    ])

    op.create_foreign_key("fk_payment_intents_currency", "payment_intents", "currencies", ["currency"], ["code"])
    op.create_foreign_key("fk_merchants_default_currency", "merchants", "currencies", ["default_currency"], ["code"])

    op.add_column("payment_intents", sa.Column("fee_minor", sa.BigInteger(), nullable=True))
    op.add_column("payment_intents", sa.Column("processor_reference", sa.String(length=64), nullable=True))
    # Payments that already succeeded keep the fee the ledger actually took
    op.execute("""
        UPDATE payment_intents pi SET fee_minor = le.amount_minor
        FROM ledger_entries le
        WHERE le.reference_id = pi.id AND le.entry_type = 'PAYMENT_SETTLEMENT' AND le.account_type = 'PLATFORM_REVENUE'
    """)
    op.create_check_constraint(
        "ck_payment_intents_fee_below_amount", "payment_intents", "fee_minor >= 0 AND fee_minor < amount_minor"
    )


def downgrade() -> None:
    op.drop_constraint("ck_payment_intents_fee_below_amount", "payment_intents", type_="check")
    op.drop_column("payment_intents", "processor_reference")
    op.drop_column("payment_intents", "fee_minor")
    op.drop_constraint("fk_merchants_default_currency", "merchants", type_="foreignkey")
    op.drop_constraint("fk_payment_intents_currency", "payment_intents", type_="foreignkey")
    op.drop_index("uq_pricing_plans_merchant_currency", table_name="pricing_plans")
    op.drop_index("uq_pricing_plans_default_currency", table_name="pricing_plans")
    op.drop_table("pricing_plans")
    op.drop_table("currencies")
