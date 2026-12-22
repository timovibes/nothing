"""
Reference data for money: which currencies can be charged, how many decimal places each has,
and the smallest and largest charge, plus the fee each merchant pays per currency.
"""

import uuid

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, SmallInteger, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.database import Base


class Currency(Base):
    """
    One row per ISO 4217 currency the platform knows. Amounts everywhere are in minor units,
    and decimal_places says how many minor units make one major unit: KES and USD have 2
    (100 cents), UGX and JPY have 0, KWD has 3.
    """

    __tablename__ = "currencies"
    __table_args__ = (
        CheckConstraint("code ~ '^[A-Z]{3}$'", name="ck_currencies_code_iso"),
        CheckConstraint("decimal_places BETWEEN 0 AND 4", name="ck_currencies_decimal_places"),
        CheckConstraint("min_charge_minor > 0 AND max_charge_minor >= min_charge_minor", name="ck_currencies_charge_range"),
    )

    code = Column(String(3), primary_key=True)
    name = Column(String(64), nullable=False)
    decimal_places = Column(SmallInteger, nullable=False)
    # A charge below this is refused when the intent is created; set so the default fee never eats it
    min_charge_minor = Column(BigInteger, nullable=False)
    max_charge_minor = Column(BigInteger, nullable=False)
    # Disabled currencies stay for old records but can't be used for new payments or merchants
    is_enabled = Column(Boolean, nullable=False, default=True)


class PricingPlan(Base):
    """
    The fee for a payment: percentage_bps basis points of the amount (290 = 2.9%) plus a fixed
    fee in the currency's minor units. A row with no merchant is the platform's default for that
    currency; a merchant's own row overrides it.
    """

    __tablename__ = "pricing_plans"
    __table_args__ = (
        CheckConstraint("percentage_bps BETWEEN 0 AND 10000", name="ck_pricing_plans_percentage_bps"),
        CheckConstraint("fixed_fee_minor >= 0", name="ck_pricing_plans_fixed_fee"),
        # One default per currency, and one plan per merchant per currency
        Index(
            "uq_pricing_plans_default_currency", "currency", unique=True,
            postgresql_where=text("merchant_id IS NULL"),
        ),
        Index(
            "uq_pricing_plans_merchant_currency", "merchant_id", "currency", unique=True,
            postgresql_where=text("merchant_id IS NOT NULL"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id = Column(UUID(as_uuid=True), ForeignKey("merchants.id"), nullable=True)
    currency = Column(String(3), ForeignKey("currencies.code"), nullable=False)
    percentage_bps = Column(Integer, nullable=False)
    fixed_fee_minor = Column(BigInteger, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    currency_info = relationship("Currency")
