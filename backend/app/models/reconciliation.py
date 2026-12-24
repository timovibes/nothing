"""
One row per check of the books (reconciliation_service), clean or not. A night without a row
is a night the job didn't run.
"""

import uuid

from sqlalchemy import Column, DateTime, Integer, func
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.database import Base


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    wallets_checked = Column(Integer, nullable=False)
    transactions_checked = Column(Integer, nullable=False)
    # One object per mismatch (the fields of reconciliation_service.Mismatch), as they stood at
    # the time. An empty list when everything adds up.
    mismatches = Column(JSONB, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
