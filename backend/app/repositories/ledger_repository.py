"""
direct database queries for writing ledger entries and reading/updating wallet balances.
"""

import uuid

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.ledger import LedgerEntry, WalletBalance, LedgerAccountType, LedgerEntryDirection, LedgerEntryType


class LedgerRepository:
    def __init__(self, db: Session):
        self.db = db

    def add_entry(
        self,
        transaction_group_id: uuid.UUID,
        account_type: LedgerAccountType,
        direction: LedgerEntryDirection,
        amount_minor: int,
        currency: str,
        entry_type: LedgerEntryType,
        merchant_id: uuid.UUID | None = None,
        reference_id: uuid.UUID | None = None,
        description: str | None = None,
        *,
        livemode: bool,
    ) -> LedgerEntry:
        entry = LedgerEntry(
            transaction_group_id=transaction_group_id,
            account_type=account_type,
            merchant_id=merchant_id,
            direction=direction,
            amount_minor=amount_minor,
            currency=currency,
            entry_type=entry_type,
            reference_id=reference_id,
            description=description,
            livemode=livemode,
        )
        self.db.add(entry)
        return entry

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
        """Row-locks a wallet for the rest of the transaction; the payout sweep reads its balance this way."""
        return (
            self.db.query(WalletBalance)
            .filter(WalletBalance.id == wallet_id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )

    def _change_wallet(
        self, merchant_id: uuid.UUID, currency: str, livemode: bool, available_delta: int, settled_delta: int = 0
    ) -> WalletBalance:
        """
        Applies the change in SQL (balance = balance + delta) instead of reading the balance
        into Python and writing it back, so two changes landing together both count.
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
        return wallet

    def credit_wallet(self, merchant_id: uuid.UUID, currency: str, amount_minor: int, *, livemode: bool) -> WalletBalance:
        return self._change_wallet(merchant_id, currency, livemode, amount_minor)

    def debit_wallet_for_settlement(self, merchant_id: uuid.UUID, currency: str, amount_minor: int, *, livemode: bool) -> WalletBalance:
        return self._change_wallet(merchant_id, currency, livemode, -amount_minor, settled_delta=amount_minor)

    def debit_wallet_for_refund(self, merchant_id: uuid.UUID, currency: str, amount_minor: int, *, livemode: bool) -> WalletBalance:
        # Can go negative (a refund after the balance was paid out); recovered from the next payout
        return self._change_wallet(merchant_id, currency, livemode, -amount_minor)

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