"""
Payout model tracking each sweep of a merchant's balance from in_transit to paid (or failed).
"""

import enum
import uuid

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, String, DateTime, Enum, ForeignKey, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.database import Base


class PayoutStatus(str, enum.Enum):
    IN_TRANSIT = "in_transit"
    PAID = "paid"
    FAILED = "failed"


class Payout(Base):
    __tablename__ = "payouts"
    __table_args__ = (CheckConstraint("amount_minor > 0", name="ck_payouts_amount_positive"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id = Column(UUID(as_uuid=True), ForeignKey("merchants.id"), nullable=False, index=True)

    amount_minor = Column(BigInteger, nullable=False)
    # Test or live money. Set from the API key that created the row; the two never mix.
    livemode = Column(Boolean, nullable=False)
    currency = Column(String(3), nullable=False)

    status = Column(Enum(PayoutStatus), nullable=False, default=PayoutStatus.IN_TRANSIT)
    failure_reason = Column(String(255), nullable=True)

    # The ledger group posted when it was sent. What happened next (paid or failed) is in its own
    # group; every entry of a payout has reference_id = the payout's id.
    ledger_transaction_group_id = Column(UUID(as_uuid=True), nullable=True)

    initiated_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expected_arrival_at = Column(DateTime(timezone=True), nullable=False)
    paid_at = Column(DateTime(timezone=True), nullable=True)

    merchant = relationship("Merchant")