"""
the double-entry LedgerEntry model (one row per debit/credit) plus a WalletBalance
model that tracks each merchant's running available balance derived from those entries.
"""

import enum
import uuid

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, String, DateTime, Enum, ForeignKey, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.database import Base


class LedgerAccountType(str, enum.Enum):
    PROCESSOR_RECEIVABLE = "processor_receivable"  # asset: card payments the processor still has to pay us
    PLATFORM_CASH = "platform_cash"                # asset: money in our own bank account
    MERCHANT_PAYABLE = "merchant_payable"          # liability: what we owe a specific merchant
    PAYOUTS_IN_TRANSIT = "payouts_in_transit"      # liability: on its way to a merchant's bank, not confirmed yet
    PLATFORM_REVENUE = "platform_revenue"          # income: our fee, recognized on success


# What we hold grows with a debit; what we owe, and what we earned, grows with a credit
ASSET_ACCOUNTS = frozenset({LedgerAccountType.PROCESSOR_RECEIVABLE, LedgerAccountType.PLATFORM_CASH})


class LedgerEntryDirection(str, enum.Enum):
    DEBIT = "debit"
    CREDIT = "credit"


class LedgerEntryType(str, enum.Enum):
    PAYMENT_SETTLEMENT = "payment_settlement"      # a customer's payment succeeded
    REFUND = "refund"
    PROCESSOR_SETTLEMENT = "processor_settlement"  # the processor paid us what it owed
    PAYOUT = "payout"                              # every step of a payout: sent, paid or failed
    ADJUSTMENT = "adjustment"


class LedgerEntry(Base):
    """
    One row = one leg (debit OR credit) of a double-entry transaction.
    A single payment produces multiple LedgerEntry rows sharing the same transaction_group_id,
    and the sum of debits in that group must always equal the sum of credits.

    Written only by LedgerService.post(), and never changed afterwards.
    """
    __tablename__ = "ledger_entries"
    __table_args__ = (CheckConstraint("amount_minor > 0", name="ck_ledger_entries_amount_positive"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    # Groups all legs of one accounting transaction together (e.g. one payment = 3 rows, same group id)
    transaction_group_id = Column(UUID(as_uuid=True), nullable=False, index=True)

    account_type = Column(Enum(LedgerAccountType), nullable=False)
    # The merchant whose money this is. Platform accounts (cash, revenue, ...) are tagged too, so every
    # amount can be traced back to a merchant.
    merchant_id = Column(UUID(as_uuid=True), ForeignKey("merchants.id"), nullable=True, index=True)

    direction = Column(Enum(LedgerEntryDirection), nullable=False)
    amount_minor = Column(BigInteger, nullable=False)  # always positive; direction determines debit vs credit
    # Test or live money. Set from the API key that created the row; the two never mix.
    livemode = Column(Boolean, nullable=False)
    currency = Column(String(3), nullable=False)

    entry_type = Column(Enum(LedgerEntryType), nullable=False)
    # What it is about: the payment intent (payments and refunds) or the payout. Null for processor settlements.
    reference_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    description = Column(String(500), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class WalletBalance(Base):
    """
    Denormalized running balance per merchant, per currency — avoids summing the entire
    ledger_entries table on every balance check. LedgerService.post() moves it in the same
    transaction as the entries, and the nightly reconciliation checks that the two agree.
    """
    __tablename__ = "wallet_balances"
    __table_args__ = (
        # Separate test and live wallets: test payments never add to money that gets paid out
        UniqueConstraint("merchant_id", "currency", "livemode", name="uq_wallet_balances_merchant_currency_mode"),
        # available_balance_minor may go negative (a refund after a payout); settled never can
        CheckConstraint("total_settled_minor >= 0", name="ck_wallet_balances_total_settled_not_negative"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id = Column(UUID(as_uuid=True), ForeignKey("merchants.id"), nullable=False, index=True)
    currency = Column(String(3), nullable=False)
    # Test or live money. Set from the API key that created the row; the two never mix.
    livemode = Column(Boolean, nullable=False)

    # Funds recognized as owed to the merchant but not yet paid out (settled) to their bank account
    available_balance_minor = Column(BigInteger, nullable=False, default=0)
    # Funds sent to the merchant's bank, in transit or arrived. A payout that fails comes off again.
    total_settled_minor = Column(BigInteger, nullable=False, default=0)

    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    merchant = relationship("Merchant")