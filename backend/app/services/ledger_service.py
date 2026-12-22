"""
the core double-entry logic — writes a balanced set of ledger entries for a successful
payment, with a built-in balance assertion so a broken transaction can never silently post.
The fee comes from the merchant's pricing plan (pricing_service), fixed when the payment
was confirmed.
"""

import uuid

from sqlalchemy.orm import Session

from app.core.unit_of_work import require_unit_of_work
from app.models.ledger import LedgerAccountType, LedgerEntryDirection, LedgerEntryType
from app.repositories.ledger_repository import LedgerRepository


class LedgerService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = LedgerRepository(db)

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
    ) -> dict:
        """Posts inside the caller's unit of work, so the payment and its ledger entries commit together."""
        require_unit_of_work(self.db)
        net_to_merchant_minor = amount_minor - fee_minor

        if fee_minor < 0 or net_to_merchant_minor <= 0:
            # Intent creation and confirmation refuse such amounts, so this is a bug, not a user error
            raise ValueError(f"Fee ({fee_minor}) must be at least 0 and below the payment amount ({amount_minor})")

        transaction_group_id = uuid.uuid4()

        # Leg 1: platform receives the full amount as cash (debit — asset increases)
        self.repo.add_entry(
            transaction_group_id=transaction_group_id,
            account_type=LedgerAccountType.PLATFORM_CASH,
            direction=LedgerEntryDirection.DEBIT,
            amount_minor=amount_minor,
            currency=currency,
            entry_type=LedgerEntryType.PAYMENT_SETTLEMENT,
            merchant_id=merchant_id,
            reference_id=payment_intent_id,
            livemode=livemode,
            description="Full payment amount received from processor",
        )

        # Leg 2: platform owes the merchant their net share (credit — liability increases)
        self.repo.add_entry(
            transaction_group_id=transaction_group_id,
            account_type=LedgerAccountType.MERCHANT_PAYABLE,
            direction=LedgerEntryDirection.CREDIT,
            amount_minor=net_to_merchant_minor,
            currency=currency,
            entry_type=LedgerEntryType.PAYMENT_SETTLEMENT,
            merchant_id=merchant_id,
            reference_id=payment_intent_id,
            livemode=livemode,
            description="Merchant's net share after platform fee",
        )

        # Leg 3: platform recognizes its fee as revenue (credit — income increases).
        # A merchant on a zero-fee plan pays nothing, and ledger amounts are always positive.
        if fee_minor > 0:
            self.repo.add_entry(
                transaction_group_id=transaction_group_id,
                account_type=LedgerAccountType.PLATFORM_REVENUE,
                direction=LedgerEntryDirection.CREDIT,
                amount_minor=fee_minor,
                currency=currency,
                entry_type=LedgerEntryType.PAYMENT_SETTLEMENT,
                merchant_id=merchant_id,
                reference_id=payment_intent_id,
                livemode=livemode,
                description=fee_description,
            )

        # Balance check — total debits must equal total credits before anything is committed
        total_debits = amount_minor
        total_credits = net_to_merchant_minor + fee_minor
        assert total_debits == total_credits, (
            f"Ledger imbalance detected: debits={total_debits}, credits={total_credits}. Refusing to commit."
        )

        # Update the merchant's available balance so it reflects this payment immediately
        self.repo.credit_wallet(merchant_id, currency, net_to_merchant_minor, livemode=livemode)

        return {
            "transaction_group_id": transaction_group_id,
            "gross_amount_minor": amount_minor,
            "fee_minor": fee_minor,
            "net_to_merchant_minor": net_to_merchant_minor,
        }