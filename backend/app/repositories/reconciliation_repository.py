"""
the queries that check the books, and the record of each check.

Every check is a single SQL statement, so it sees the database at one moment. A payment, refund
or payout that commits meanwhile is either entirely in it or not at all, because each writes its
ledger entries and its wallet or payout row in one transaction. So a busy platform never looks
like a mismatch.
"""

from sqlalchemy import Row, and_, func, or_, select
from sqlalchemy.orm import Session

from app.models.ledger import LedgerAccountType, LedgerEntry, LedgerEntryDirection, LedgerEntryType, WalletBalance
from app.models.reconciliation import ReconciliationRun
from app.models.settlement import Payout, PayoutStatus
from app.repositories.ledger_repository import NET_CREDIT


class ReconciliationRepository:
    def __init__(self, db: Session):
        self.db = db

    def wallets_off_ledger(self) -> list[Row]:
        """
        Wallets that differ from what the ledger says the merchant is owed (available) or was
        paid out (settled). Also finds ledger balances that have no wallet, which count as 0.
        """
        ledger = (
            select(
                LedgerEntry.merchant_id,
                LedgerEntry.currency,
                LedgerEntry.livemode,
                func.sum(NET_CREDIT).label("available"),
                func.sum(-NET_CREDIT).filter(LedgerEntry.entry_type == LedgerEntryType.PAYOUT).label("settled"),
            )
            .where(LedgerEntry.account_type == LedgerAccountType.MERCHANT_PAYABLE)
            .group_by(LedgerEntry.merchant_id, LedgerEntry.currency, LedgerEntry.livemode)
            .subquery()
        )
        wallet_available = func.coalesce(WalletBalance.available_balance_minor, 0)
        wallet_settled = func.coalesce(WalletBalance.total_settled_minor, 0)
        ledger_available = func.coalesce(ledger.c.available, 0)
        ledger_settled = func.coalesce(ledger.c.settled, 0)
        return list(
            self.db.execute(
                select(
                    func.coalesce(WalletBalance.merchant_id, ledger.c.merchant_id).label("merchant_id"),
                    func.coalesce(WalletBalance.currency, ledger.c.currency).label("currency"),
                    func.coalesce(WalletBalance.livemode, ledger.c.livemode).label("livemode"),
                    wallet_available.label("wallet_available"),
                    ledger_available.label("ledger_available"),
                    wallet_settled.label("wallet_settled"),
                    ledger_settled.label("ledger_settled"),
                )
                .select_from(WalletBalance)
                .join(
                    ledger,
                    and_(
                        ledger.c.merchant_id == WalletBalance.merchant_id,
                        ledger.c.currency == WalletBalance.currency,
                        ledger.c.livemode == WalletBalance.livemode,
                    ),
                    full=True,
                )
                .where(or_(wallet_available != ledger_available, wallet_settled != ledger_settled))
            )
        )

    def broken_transactions(self) -> list[Row]:
        """Ledger groups whose debits and credits differ, or whose legs disagree on currency, mode or merchant."""
        debits = func.coalesce(
            func.sum(LedgerEntry.amount_minor).filter(LedgerEntry.direction == LedgerEntryDirection.DEBIT), 0
        )
        credits = func.coalesce(
            func.sum(LedgerEntry.amount_minor).filter(LedgerEntry.direction == LedgerEntryDirection.CREDIT), 0
        )
        currencies = LedgerEntry.currency.distinct()
        modes = LedgerEntry.livemode.distinct()
        merchants = LedgerEntry.merchant_id.distinct()
        return list(
            self.db.execute(
                select(
                    LedgerEntry.transaction_group_id,
                    debits.label("debits"),
                    credits.label("credits"),
                    func.array_agg(currencies).label("currencies"),
                    func.array_agg(modes).label("modes"),
                    func.array_agg(merchants).label("merchant_ids"),
                )
                .group_by(LedgerEntry.transaction_group_id)
                .having(
                    or_(debits != credits, func.count(currencies) > 1, func.count(modes) > 1, func.count(merchants) > 1)
                )
            )
        )

    def payouts_off_ledger(self) -> list[Row]:
        """
        Payouts for which payouts_in_transit doesn't hold exactly what it should: the payout's
        amount while it is in transit, and nothing once it is paid or failed.
        """
        ledger = (
            select(
                LedgerEntry.reference_id,
                LedgerEntry.merchant_id,
                LedgerEntry.currency,
                LedgerEntry.livemode,
                func.sum(NET_CREDIT).label("in_transit"),
            )
            .where(LedgerEntry.account_type == LedgerAccountType.PAYOUTS_IN_TRANSIT)
            .group_by(LedgerEntry.reference_id, LedgerEntry.merchant_id, LedgerEntry.currency, LedgerEntry.livemode)
            .subquery()
        )
        payout = select(Payout).where(Payout.status == PayoutStatus.IN_TRANSIT).subquery()
        payout_amount = func.coalesce(payout.c.amount_minor, 0)
        ledger_amount = func.coalesce(ledger.c.in_transit, 0)
        return list(
            self.db.execute(
                select(
                    func.coalesce(payout.c.id, ledger.c.reference_id).label("payout_id"),
                    func.coalesce(payout.c.merchant_id, ledger.c.merchant_id).label("merchant_id"),
                    func.coalesce(payout.c.currency, ledger.c.currency).label("currency"),
                    func.coalesce(payout.c.livemode, ledger.c.livemode).label("livemode"),
                    payout_amount.label("payout_amount"),
                    ledger_amount.label("ledger_amount"),
                )
                .select_from(payout)
                .join(
                    ledger,
                    and_(
                        ledger.c.reference_id == payout.c.id,
                        ledger.c.merchant_id == payout.c.merchant_id,
                        ledger.c.currency == payout.c.currency,
                        ledger.c.livemode == payout.c.livemode,
                    ),
                    full=True,
                )
                .where(payout_amount != ledger_amount)
            )
        )

    def count_wallets(self) -> int:
        return self.db.query(func.count(WalletBalance.id)).scalar()

    def count_transactions(self) -> int:
        return self.db.query(func.count(LedgerEntry.transaction_group_id.distinct())).scalar()

    def create_run(self, wallets_checked: int, transactions_checked: int, mismatches: list[dict]) -> ReconciliationRun:
        run = ReconciliationRun(
            wallets_checked=wallets_checked, transactions_checked=transactions_checked, mismatches=mismatches
        )
        self.db.add(run)
        return run

    def list_runs(self, limit: int) -> list[ReconciliationRun]:
        return self.db.query(ReconciliationRun).order_by(ReconciliationRun.created_at.desc()).limit(limit).all()
