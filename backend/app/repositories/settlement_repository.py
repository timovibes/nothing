"""direct database queries for creating and updating payout records."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.settlement import Payout, PayoutStatus
from app.models.ledger import WalletBalance
from app.models.merchant import KycStatus, Merchant

# KYC approved, and not frozen by the reconciliation
_MAY_BE_PAID_OUT = (Merchant.kyc_status == KycStatus.APPROVED, Merchant.payouts_frozen_at.is_(None))


class SettlementRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_wallets_due_for_payout(self) -> list[WalletBalance]:
        """
        Only real money goes to a bank: live wallets with a positive balance, of merchants who may
        be paid out. Test-mode balances are never paid out.
        """
        return (
            self.db.query(WalletBalance)
            .join(Merchant, Merchant.id == WalletBalance.merchant_id)
            .filter(WalletBalance.livemode.is_(True), WalletBalance.available_balance_minor > 0, *_MAY_BE_PAID_OUT)
            .all()
        )

    def may_be_paid_out(self, merchant_id: uuid.UUID) -> bool:
        """As it stands right now, for a sweep that listed its wallets a moment ago."""
        return self.db.query(Merchant.id).filter(Merchant.id == merchant_id, *_MAY_BE_PAID_OUT).first() is not None

    def create_payout(
        self,
        merchant_id: uuid.UUID,
        amount_minor: int,
        currency: str,
        expected_arrival_at: datetime,
        ledger_transaction_group_id: uuid.UUID,
        *,
        payout_id: uuid.UUID,
        livemode: bool,
    ) -> Payout:
        payout = Payout(
            id=payout_id,
            merchant_id=merchant_id,
            amount_minor=amount_minor,
            currency=currency,
            status=PayoutStatus.IN_TRANSIT,
            expected_arrival_at=expected_arrival_at,
            ledger_transaction_group_id=ledger_transaction_group_id,
            livemode=livemode,
        )
        self.db.add(payout)
        return payout

    def get_due_in_transit_payouts(self, ignore_date_check: bool = False) -> list[Payout]:
        query = self.db.query(Payout).filter(Payout.status == PayoutStatus.IN_TRANSIT)
        if not ignore_date_check:
            query = query.filter(Payout.expected_arrival_at <= datetime.now(timezone.utc))
        return query.all()

    def mark_paid(self, payout: Payout) -> bool:
        return self._finish(payout, status=PayoutStatus.PAID, paid_at=datetime.now(timezone.utc))

    def mark_failed(self, payout: Payout, reason: str) -> bool:
        return self._finish(payout, status=PayoutStatus.FAILED, failure_reason=reason)

    def _finish(self, payout: Payout, **values) -> bool:
        """
        in_transit -> paid or failed, only if it is still in transit. Returns False when another
        worker got there first, so it is not posted to the ledger, or announced, twice.
        """
        result = self.db.execute(
            update(Payout)
            .where(Payout.id == payout.id, Payout.status == PayoutStatus.IN_TRANSIT)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        self.db.expire(payout)
        return result.rowcount == 1

    def list_for_merchant(self, merchant_id: uuid.UUID, *, livemode: bool) -> list[Payout]:
        return (
            self.db.query(Payout)
            .filter(Payout.merchant_id == merchant_id, Payout.livemode == livemode)
            .order_by(Payout.initiated_at.desc())
            .all()
        )