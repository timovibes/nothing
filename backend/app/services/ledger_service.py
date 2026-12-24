"""
the double-entry ledger. post() is the only way to write to it: it refuses a transaction whose
debits and credits differ, and moves the merchant's wallet in the same step.

Every event that moves money, and what it posts:

    event               debit                   credit
    payment succeeds    processor_receivable    merchant_payable (net) + platform_revenue (fee)
    refund              merchant_payable        processor_receivable
    processor pays us   platform_cash           processor_receivable
    payout sent         merchant_payable        payouts_in_transit
    payout paid         payouts_in_transit      platform_cash
    payout failed       payouts_in_transit      merchant_payable
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.core.unit_of_work import require_unit_of_work
from app.models.ledger import LedgerAccountType, LedgerEntry, LedgerEntryDirection, LedgerEntryType
from app.repositories.ledger_repository import LedgerRepository

PROCESSOR_RECEIVABLE = LedgerAccountType.PROCESSOR_RECEIVABLE
PLATFORM_CASH = LedgerAccountType.PLATFORM_CASH
MERCHANT_PAYABLE = LedgerAccountType.MERCHANT_PAYABLE
PAYOUTS_IN_TRANSIT = LedgerAccountType.PAYOUTS_IN_TRANSIT
PLATFORM_REVENUE = LedgerAccountType.PLATFORM_REVENUE


class LedgerPostingError(ValueError):
    """The transaction can't be posted as it stands. Always a bug in the caller, never a user error."""


@dataclass(frozen=True)
class Leg:
    account: LedgerAccountType
    direction: LedgerEntryDirection
    amount_minor: int
    description: str


def debit(account: LedgerAccountType, amount_minor: int, description: str) -> Leg:
    return Leg(account, LedgerEntryDirection.DEBIT, amount_minor, description)


def credit(account: LedgerAccountType, amount_minor: int, description: str) -> Leg:
    return Leg(account, LedgerEntryDirection.CREDIT, amount_minor, description)


@dataclass(frozen=True)
class LedgerTransaction:
    """
    One event, as legs that must balance. The merchant, currency and mode belong to the whole
    transaction and not to a leg, so its legs can never disagree on them.
    """

    entry_type: LedgerEntryType
    merchant_id: uuid.UUID
    currency: str
    livemode: bool
    legs: tuple[Leg, ...]
    reference_id: uuid.UUID | None = None


class LedgerService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = LedgerRepository(db)

    def post(self, transaction: LedgerTransaction) -> uuid.UUID:
        """
        Writes the transaction's legs as one group and returns the group's id. The wallet moves
        by exactly what the merchant_payable legs say, so no caller can forget it or get it wrong.

        Runs inside the caller's unit of work: the entries commit together with the payment,
        refund or payout they describe, or not at all.
        """
        require_unit_of_work(self.db)
        _check(transaction)

        group_id = uuid.uuid4()
        self.repo.add_entries([
            LedgerEntry(
                transaction_group_id=group_id,
                account_type=leg.account,
                direction=leg.direction,
                amount_minor=leg.amount_minor,
                description=leg.description,
                merchant_id=transaction.merchant_id,
                currency=transaction.currency,
                livemode=transaction.livemode,
                entry_type=transaction.entry_type,
                reference_id=transaction.reference_id,
            )
            for leg in transaction.legs
        ])

        payable = [leg for leg in transaction.legs if leg.account is MERCHANT_PAYABLE]
        owed_change = _total(payable, LedgerEntryDirection.CREDIT) - _total(payable, LedgerEntryDirection.DEBIT)
        if owed_change:
            # A payout moves money from available to settled, and a failed one moves it back
            settled_change = -owed_change if transaction.entry_type is LedgerEntryType.PAYOUT else 0
            self.repo.change_wallet(
                transaction.merchant_id,
                transaction.currency,
                livemode=transaction.livemode,
                available_delta=owed_change,
                settled_delta=settled_change,
            )
        return group_id

    # ---------- one method per event ----------

    def record_successful_payment(
        self,
        merchant_id: uuid.UUID,
        payment_intent_id: uuid.UUID,
        amount_minor: int,
        currency: str,
        fee_minor: int,
        *,
        livemode: bool,
        fee_description: str = "Platform fee",
    ) -> uuid.UUID:
        """The fee comes from the merchant's pricing plan (pricing_service), fixed when the payment was confirmed."""
        if not 0 <= fee_minor < amount_minor:
            # Intent creation and confirmation refuse such amounts, so this is a bug, not a user error
            raise LedgerPostingError(f"Fee ({fee_minor}) must be at least 0 and below the payment amount ({amount_minor})")

        legs = [
            debit(PROCESSOR_RECEIVABLE, amount_minor, "Customer's payment, owed to us by the processor"),
            credit(MERCHANT_PAYABLE, amount_minor - fee_minor, "Merchant's net share after platform fee"),
        ]
        if fee_minor:  # a merchant on a zero-fee plan has no revenue leg
            legs.append(credit(PLATFORM_REVENUE, fee_minor, fee_description))
        return self.post(LedgerTransaction(
            entry_type=LedgerEntryType.PAYMENT_SETTLEMENT,
            merchant_id=merchant_id,
            currency=currency,
            livemode=livemode,
            legs=tuple(legs),
            reference_id=payment_intent_id,
        ))

    def record_refund(
        self, merchant_id: uuid.UUID, payment_intent_id: uuid.UUID, amount_minor: int, currency: str, *, livemode: bool
    ) -> uuid.UUID:
        """
        The processor pays the customer back and takes it off what it owes us. The merchant
        carries the full amount, because the platform fee is not given back. That can push
        their balance below zero; their next payments make up for it.
        """
        return self.post(LedgerTransaction(
            entry_type=LedgerEntryType.REFUND,
            merchant_id=merchant_id,
            currency=currency,
            livemode=livemode,
            legs=(
                debit(MERCHANT_PAYABLE, amount_minor, "Refund taken from the merchant's balance; platform fee not returned"),
                credit(PROCESSOR_RECEIVABLE, amount_minor, "Refund paid to the customer by the processor"),
            ),
            reference_id=payment_intent_id,
        ))

    def record_processor_settlement(self, merchant_id: uuid.UUID, amount_minor: int, currency: str, *, livemode: bool) -> uuid.UUID:
        """What the processor owed us arrives. Negative when refunds were higher than payments: then we pay it."""
        if amount_minor >= 0:
            legs = (
                debit(PLATFORM_CASH, amount_minor, "Deposit from the processor"),
                credit(PROCESSOR_RECEIVABLE, amount_minor, "Paid by the processor"),
            )
        else:
            legs = (
                debit(PROCESSOR_RECEIVABLE, -amount_minor, "Refunds above payments, settled with the processor"),
                credit(PLATFORM_CASH, -amount_minor, "Withdrawal by the processor"),
            )
        return self.post(LedgerTransaction(
            entry_type=LedgerEntryType.PROCESSOR_SETTLEMENT,
            merchant_id=merchant_id,
            currency=currency,
            livemode=livemode,
            legs=legs,
        ))

    def record_payout_sent(
        self, merchant_id: uuid.UUID, payout_id: uuid.UUID, amount_minor: int, currency: str, *, livemode: bool
    ) -> uuid.UUID:
        return self._post_payout(merchant_id, payout_id, currency, livemode, (
            debit(MERCHANT_PAYABLE, amount_minor, "Balance sent to the merchant's bank account"),
            credit(PAYOUTS_IN_TRANSIT, amount_minor, "Payout on its way to the merchant's bank"),
        ))

    def record_payout_paid(
        self, merchant_id: uuid.UUID, payout_id: uuid.UUID, amount_minor: int, currency: str, *, livemode: bool
    ) -> uuid.UUID:
        return self._post_payout(merchant_id, payout_id, currency, livemode, (
            debit(PAYOUTS_IN_TRANSIT, amount_minor, "Payout arrived at the merchant's bank"),
            credit(PLATFORM_CASH, amount_minor, "Payout left our bank account"),
        ))

    def record_payout_failed(
        self, merchant_id: uuid.UUID, payout_id: uuid.UUID, amount_minor: int, currency: str, *, livemode: bool
    ) -> uuid.UUID:
        return self._post_payout(merchant_id, payout_id, currency, livemode, (
            debit(PAYOUTS_IN_TRANSIT, amount_minor, "Payout failed, no longer on its way"),
            credit(MERCHANT_PAYABLE, amount_minor, "Failed payout returned to the merchant's balance"),
        ))

    def _post_payout(
        self, merchant_id: uuid.UUID, payout_id: uuid.UUID, currency: str, livemode: bool, legs: tuple[Leg, ...]
    ) -> uuid.UUID:
        return self.post(LedgerTransaction(
            entry_type=LedgerEntryType.PAYOUT,
            merchant_id=merchant_id,
            currency=currency,
            livemode=livemode,
            legs=legs,
            reference_id=payout_id,
        ))


def _total(legs: Iterable[Leg], direction: LedgerEntryDirection) -> int:
    return sum(leg.amount_minor for leg in legs if leg.direction is direction)


def _check(transaction: LedgerTransaction) -> None:
    # Raises rather than asserts: python -O strips asserts, and this must never be skipped
    what = transaction.entry_type.value
    if len(transaction.legs) < 2:
        raise LedgerPostingError(f"A {what} transaction needs at least two legs, got {len(transaction.legs)}")
    for leg in transaction.legs:
        if type(leg.amount_minor) is not int or leg.amount_minor <= 0:
            raise LedgerPostingError(
                f"A {what} transaction has an amount of {leg.amount_minor!r} on {leg.account.value}: "
                "amounts are whole minor units above zero, and the direction says which way they go"
            )
    debited = _total(transaction.legs, LedgerEntryDirection.DEBIT)
    credited = _total(transaction.legs, LedgerEntryDirection.CREDIT)
    if debited != credited:
        raise LedgerPostingError(f"A {what} transaction does not balance: debits {debited}, credits {credited}")
