"""response schemas for the ledger checks an admin sees."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class LedgerMismatch(BaseModel):
    check: Literal["wallet", "transaction", "payout"]
    merchant_id: uuid.UUID | None
    business_name: str | None
    livemode: bool
    currency: str
    reference_id: uuid.UUID | None  # the ledger transaction or payout; null for a wallet
    detail: str


class ReconciliationRunResponse(BaseModel):
    id: uuid.UUID
    wallets_checked: int
    transactions_checked: int
    mismatches: list[LedgerMismatch]
    created_at: datetime

    model_config = {"from_attributes": True}
