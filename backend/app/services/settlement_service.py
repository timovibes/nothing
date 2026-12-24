"""
 the settlement business logic, in the order money moves: the processor pays us, every
 merchant's balance is swept into a T+2 in_transit payout, and payouts that are due become
 paid. Every step posts to the ledger in the same transaction.
"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.unit_of_work import unit_of_work
from app.models.ledger import LedgerAccountType
from app.models.settlement import Payout
from app.repositories.settlement_repository import SettlementRepository
from app.repositories.ledger_repository import LedgerRepository
from app.repositories.pricing_repository import PricingRepository
from app.services.ledger_service import LedgerService
from app.services.reconciliation_service import ReconciliationService
from app.services.webhook_service import WebhookService
from app.services.notification_service import NotificationService, build_payout_paid
from app.models.notification import NotificationType
from app.repositories.merchant_repository import MerchantRepository

SETTLEMENT_DELAY_DAYS = 2


class SettlementService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = SettlementRepository(db)
        self.ledger = LedgerService(db)
        self.ledger_repo = LedgerRepository(db)
        self.reconciliation = ReconciliationService(db)
        self.webhook_service = WebhookService(db)
        self.notification_service = NotificationService(db)
        self.merchant_repo = MerchantRepository(db)

    def settle_processor_receivables(self) -> list[dict]:
        """
        The processor's daily deposit (simulated): it pays us every payment since the last one,
        minus the refunds. When refunds were higher, it takes the difference from us instead.
        """
        results = []
        for merchant_id, currency, livemode in self.ledger_repo.list_open_receivables():
            with unit_of_work(self.db):
                # With the wallet locked no payment or refund can change what is open, so read it
                # again now: if another worker settled it meanwhile, there is nothing left to post.
                wallet = self.ledger_repo.get_or_create_wallet(merchant_id, currency, livemode=livemode)
                self.ledger_repo.lock_wallet(wallet.id)
                amount = self.ledger_repo.balance(
                    LedgerAccountType.PROCESSOR_RECEIVABLE, merchant_id, currency, livemode=livemode
                )
                if amount == 0:
                    continue
                self.ledger.record_processor_settlement(merchant_id, amount, currency, livemode=livemode)
            results.append({"merchant_id": merchant_id, "currency": currency, "livemode": livemode, "amount_minor": amount})
        return results

    def sweep_all_merchant_balances(self) -> list[dict]:
        """
        Sends every merchant's live available balance to their bank as a new Payout. In the ledger
        the money moves from merchant_payable to payouts_in_transit until the bank confirms it.
        """
        results = []
        wallet_off_ledger = False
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
                if not self.repo.may_be_paid_out(wallet.merchant_id):
                    continue  # payouts were frozen since the list was made
                amount_to_sweep = wallet.available_balance_minor

                # The last check before money leaves, in case tonight's reconciliation is late or
                # failed: never pay out a balance that the ledger doesn't back up.
                owed = self.ledger_repo.balance(
                    LedgerAccountType.MERCHANT_PAYABLE, wallet.merchant_id, wallet.currency, livemode=wallet.livemode
                )
                if owed != amount_to_sweep:
                    wallet_off_ledger = True
                    continue

                payout_id = uuid.uuid4()
                expected_arrival = datetime.now(timezone.utc) + timedelta(days=SETTLEMENT_DELAY_DAYS)
                transaction_group_id = self.ledger.record_payout_sent(
                    wallet.merchant_id, payout_id, amount_to_sweep, wallet.currency, livemode=wallet.livemode
                )
                payout = self.repo.create_payout(
                    merchant_id=wallet.merchant_id,
                    amount_minor=amount_to_sweep,
                    currency=wallet.currency,
                    expected_arrival_at=expected_arrival,
                    ledger_transaction_group_id=transaction_group_id,
                    payout_id=payout_id,
                    livemode=wallet.livemode,
                )

            results.append({
                "merchant_id": wallet.merchant_id,
                "payout_id": payout.id,
                "amount_minor": amount_to_sweep,
                "expected_arrival_at": expected_arrival,
            })

        if wallet_off_ledger:
            self.reconciliation.run()  # finds it too, freezes that merchant and alerts the admins

        return results

    def process_due_payouts(self, ignore_date_check: bool = False) -> list[uuid.UUID]:
        due_payouts = self.repo.get_due_in_transit_payouts(ignore_date_check=ignore_date_check)
        paid_ids = []

        for payout in due_payouts:
            # Marking it paid, its ledger entries, webhook event and email are one unit of work per payout
            with unit_of_work(self.db):
                if not self.repo.mark_paid(payout):
                    continue  # another worker paid it first

                self.ledger.record_payout_paid(
                    payout.merchant_id, payout.id, payout.amount_minor, payout.currency, livemode=payout.livemode
                )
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

    def fail_payout(self, payout: Payout, reason: str) -> bool:
        """
        The bank couldn't deliver it: the payout is marked failed and the money returns to the
        merchant's balance. False if it is no longer in transit. Nothing calls this yet; Phase 2's
        bank transfer adapter will, and adds the payout.failed webhook.
        """
        with unit_of_work(self.db):
            if not self.repo.mark_failed(payout, reason):
                return False
            self.ledger.record_payout_failed(
                payout.merchant_id, payout.id, payout.amount_minor, payout.currency, livemode=payout.livemode
            )
        return True

    def list_payouts_for_merchant(self, merchant_id: uuid.UUID, *, livemode: bool):
        return self.repo.list_for_merchant(merchant_id, livemode=livemode)