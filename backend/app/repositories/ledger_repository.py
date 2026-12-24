"""
direct database queries for the ledger and the wallets. add_entries() and change_wallet() are
for LedgerService.post() only; everything else goes through it.
"""

import uuid

from sqlalchemy import Row, case, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.ledger import ASSET_ACCOUNTS, LedgerAccountType, LedgerEntry, LedgerEntryDirection, WalletBalance

# An entry's amount with its sign, for summing: credits add, debits subtract
NET_CREDIT = case(
    (LedgerEntry.direction == LedgerEntryDirection.CREDIT, LedgerEntry.amount_minor),
    else_=-LedgerEntry.amount_minor,
)


class LedgerRepository:
    def __init__(self, db: Session):
        self.db = db

    def add_entries(self, entries: list[LedgerEntry]) -> None:
        self.db.add_all(entries)
        self.db.flush()  # a row the database refuses fails here, at the posting, not later at commit

    def balance(self, account: LedgerAccountType, merchant_id: uuid.UUID, currency: str, *, livemode: bool) -> int:
        """One merchant's share of an account: what we hold for an asset, what we owe or earned for the rest."""
        net_credit = (
            self.db.query(func.coalesce(func.sum(NET_CREDIT), 0))
            .filter(
                LedgerEntry.account_type == account,
                LedgerEntry.merchant_id == merchant_id,
                LedgerEntry.currency == currency,
                LedgerEntry.livemode == livemode,
            )
            .scalar()
        )
        return int(-net_credit if account in ASSET_ACCOUNTS else net_credit)

    def list_open_receivables(self) -> list[Row[tuple[uuid.UUID, str, bool]]]:
        """The (merchant, currency, mode) of every balance the processor hasn't settled with us yet."""
        return list(
            self.db.execute(
                select(LedgerEntry.merchant_id, LedgerEntry.currency, LedgerEntry.livemode)
                .where(LedgerEntry.account_type == LedgerAccountType.PROCESSOR_RECEIVABLE)
                .group_by(LedgerEntry.merchant_id, LedgerEntry.currency, LedgerEntry.livemode)
                .having(func.sum(NET_CREDIT) != 0)
            )
        )

    def find_wallet(self, merchant_id: uuid.UUID, currency: str, *, livemode: bool) -> WalletBalance | None:
        return (
            self.db.query(WalletBalance)
            .filter(
                WalletBalance.merchant_id == merchant_id,
                WalletBalance.currency == currency,
                WalletBalance.livemode == livemode,
            )
            .one_or_none()
        )

    def get_or_create_wallet(self, merchant_id: uuid.UUID, currency: str, *, livemode: bool) -> WalletBalance:
        wallet = self.find_wallet(merchant_id, currency, livemode=livemode)
        if wallet is not None:
            return wallet

        # A merchant's first two payments can both get here. The unique key lets one insert win;
        # the other waits for it, inserts nothing, and picks up the same wallet below.
        self.db.execute(
            insert(WalletBalance)
            .values(
                id=uuid.uuid4(),
                merchant_id=merchant_id,
                currency=currency,
                livemode=livemode,
                available_balance_minor=0,
                total_settled_minor=0,
            )
            .on_conflict_do_nothing(constraint="uq_wallet_balances_merchant_currency_mode")
        )
        return self.find_wallet(merchant_id, currency, livemode=livemode)

    def lock_wallet(self, wallet_id: uuid.UUID) -> WalletBalance | None:
        """
        Row-locks a wallet for the rest of the transaction. Every payment and refund, and every
        payout sent or failed, updates this row in the same transaction as its ledger entries. So
        while it is locked, neither what we owe this merchant nor what the processor owes us for
        them can change.
        """
        return (
            self.db.query(WalletBalance)
            .filter(WalletBalance.id == wallet_id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )

    def change_wallet(
        self, merchant_id: uuid.UUID, currency: str, *, livemode: bool, available_delta: int, settled_delta: int
    ) -> None:
        """
        Applies the change in SQL (balance = balance + delta) instead of reading the balance
        into Python and writing it back, so two changes landing together both count. The
        available balance can go negative: a refund after the money was paid out.
        """
        wallet = self.get_or_create_wallet(merchant_id, currency, livemode=livemode)
        self.db.execute(
            update(WalletBalance)
            .where(WalletBalance.id == wallet.id)
            .values(
                available_balance_minor=WalletBalance.available_balance_minor + available_delta,
                total_settled_minor=WalletBalance.total_settled_minor + settled_delta,
            )
            .execution_options(synchronize_session=False)
        )
        self.db.expire(wallet)  # reload the new balance on next access

    def get_entries_for_transaction(self, transaction_group_id: uuid.UUID) -> list[LedgerEntry]:
        return self.db.query(LedgerEntry).filter(LedgerEntry.transaction_group_id == transaction_group_id).all()

    def get_entries_for_merchant(self, merchant_id: uuid.UUID, *, livemode: bool, limit: int = 100) -> list[LedgerEntry]:
        return (
            self.db.query(LedgerEntry)
            .filter(LedgerEntry.merchant_id == merchant_id, LedgerEntry.livemode == livemode)
            .order_by(LedgerEntry.created_at.desc())
            .limit(limit)
            .all()
        )