"""
 the actual settlement business logic — sweeps every merchant's positive balance into a T+2
 in_transit payout (with matching ledger entries), and separately flips due payouts to paid.
"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.unit_of_work import unit_of_work
from app.models.ledger import LedgerAccountType, LedgerEntryDirection, LedgerEntryType
from app.repositories.settlement_repository import SettlementRepository
from app.repositories.ledger_repository import LedgerRepository
from app.repositories.pricing_repository import PricingRepository
from app.services.webhook_service import WebhookService
from app.services.notification_service import NotificationService, build_payout_paid
from app.models.notification import NotificationType
from app.repositories.merchant_repository import MerchantRepository

SETTLEMENT_DELAY_DAYS = 2


class SettlementService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = SettlementRepository(db)
        self.ledger_repo = LedgerRepository(db)
        self.webhook_service = WebhookService(db)
        self.notification_service = NotificationService(db)
        self.merchant_repo = MerchantRepository(db)

    def sweep_all_merchant_balances(self) -> list[dict]:
        """
        Pulls every KYC-approved merchant's live available_balance_minor into a new Payout,
        zeroes their available balance, and posts the matching ledger entries:
        platform_cash decreases (credit), merchant_payable decreases (debit) —
        because the platform's obligation to the merchant is now in transit to their bank.
        """
        results = []
        wallet_ids = [wallet.id for wallet in self.repo.get_wallets_due_for_payout()]

        for wallet_id in wallet_ids:
            # Each merchant's sweep is its own transaction: one failing never undoes another's
            with unit_of_work(self.db):
                # Lock the wallet and read the balance now, not from the list above: a payment
                # landing meanwhile then waits for this sweep and is added on top afterwards,
                # instead of being overwritten, and a second sweep can't pay the same money out.
                wallet = self.ledger_repo.lock_wallet(wallet_id)
                if wallet is None or wallet.available_balance_minor <= 0:
                    continue
                amount_to_sweep = wallet.available_balance_minor
                transaction_group_id = uuid.uuid4()
                expected_arrival = datetime.now(timezone.utc) + timedelta(days=SETTLEMENT_DELAY_DAYS)

                # Leg 1: platform cash decreases (credit) — money is leaving the platform's account
                self.ledger_repo.add_entry(
                    transaction_group_id=transaction_group_id,
                    account_type=LedgerAccountType.PLATFORM_CASH,
                    direction=LedgerEntryDirection.CREDIT,
                    amount_minor=amount_to_sweep,
                    currency=wallet.currency,
                    entry_type=LedgerEntryType.PAYOUT,
                    merchant_id=wallet.merchant_id,
                    livemode=wallet.livemode,
                    description="Funds swept for payout to merchant bank account",
                )

                # Leg 2: merchant_payable decreases (debit) — we no longer owe this, it's in transit
                self.ledger_repo.add_entry(
                    transaction_group_id=transaction_group_id,
                    account_type=LedgerAccountType.MERCHANT_PAYABLE,
                    direction=LedgerEntryDirection.DEBIT,
                    amount_minor=amount_to_sweep,
                    currency=wallet.currency,
                    entry_type=LedgerEntryType.PAYOUT,
                    merchant_id=wallet.merchant_id,
                    livemode=wallet.livemode,
                    description="Merchant payable cleared, funds now in transit",
                )

                payout = self.repo.create_payout(
                    merchant_id=wallet.merchant_id,
                    amount_minor=amount_to_sweep,
                    currency=wallet.currency,
                    expected_arrival_at=expected_arrival,
                    ledger_transaction_group_id=transaction_group_id,
                    livemode=wallet.livemode,
                )

                # Zero out the available balance now that it's been swept into a payout
                self.ledger_repo.debit_wallet_for_settlement(
                    wallet.merchant_id, wallet.currency, amount_to_sweep, livemode=wallet.livemode
                )

            results.append({
                "merchant_id": wallet.merchant_id,
                "payout_id": payout.id,
                "amount_minor": amount_to_sweep,
                "expected_arrival_at": expected_arrival,
            })

        return results

    def process_due_payouts(self, ignore_date_check: bool = False) -> list[uuid.UUID]:
        due_payouts = self.repo.get_due_in_transit_payouts(ignore_date_check=ignore_date_check)
        paid_ids = []

        for payout in due_payouts:
            # Marking it paid, its webhook event and its email are one unit of work per payout
            with unit_of_work(self.db):
                if not self.repo.mark_paid(payout):
                    continue  # another worker paid it first

                self.webhook_service.emit_event(
                    payout.merchant_id,
                    "payout.paid",
                    {
                        "payout_id": str(payout.id),
                        "amount_minor": payout.amount_minor,
                        "currency": payout.currency,
                    },
                    livemode=payout.livemode,
                )

                merchant = self.merchant_repo.get_by_id(payout.merchant_id)
                if merchant and merchant.business_email:
                    subject, body = build_payout_paid(
                        payout.amount_minor, payout.currency, PricingRepository(self.db).get_currency(payout.currency).decimal_places
                    )
                    self.notification_service.send_notification(
                        merchant_id=payout.merchant_id,
                        notification_type=NotificationType.PAYOUT_PAID,
                        recipient_email=merchant.business_email,
                        subject=subject,
                        body=body,
                    )
            paid_ids.append(payout.id)

        return paid_ids

    def list_payouts_for_merchant(self, merchant_id: uuid.UUID, *, livemode: bool):
        return self.repo.list_for_merchant(merchant_id, livemode=livemode)