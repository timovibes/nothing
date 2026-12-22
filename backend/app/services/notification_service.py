"""
builds the subject/body for each notification type and sends it through the email
adapter once the transaction that triggered it commits, recording the outcome regardless
of success or failure.
"""

import uuid

from sqlalchemy.orm import Session

from app.core.money import format_minor
from app.core.unit_of_work import after_commit, unit_of_work
from app.models.notification import NotificationType, NotificationStatus
from app.repositories.notification_repository import NotificationRepository
from app.services.email_adapter import get_email_adapter


class NotificationService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = NotificationRepository(db)
        self.email_adapter = get_email_adapter()

    def send_notification(
        self,
        merchant_id: uuid.UUID,
        notification_type: NotificationType,
        recipient_email: str,
        subject: str,
        body: str,
        customer_id: uuid.UUID | None = None,
    ) -> None:
        """
        Sends after the current unit of work commits, never before: a receipt must not go out
        for a payment that then rolls back. Must be called inside unit_of_work(db).
        """

        def deliver():
            result = self.email_adapter.send(to_email=recipient_email, subject=subject, body=body)
            with unit_of_work(self.db):
                self.repo.create(
                    merchant_id=merchant_id,
                    customer_id=customer_id,
                    notification_type=notification_type,
                    recipient=recipient_email,
                    subject=subject,
                    body=body,
                    status=NotificationStatus.SENT if result.success else NotificationStatus.FAILED,
                    error_message=result.error_message,
                )

        after_commit(self.db, deliver)

    def list_notifications(self, merchant_id: uuid.UUID):
        return self.repo.list_for_merchant(merchant_id)


# --- Message builders — one function per notification type, kept separate from delivery logic ---
# Amounts are shown with the currency's own decimal places: KES 1,500.00, UGX 1,500, KWD 1.500

def build_payment_receipt(amount_minor: int, currency: str, decimal_places: int, description: str | None) -> tuple[str, str]:
    amount_display = format_minor(amount_minor, decimal_places)
    subject = f"Payment received: {currency} {amount_display}"
    body = (
        f"A payment of {currency} {amount_display} was successfully processed.\n"
        f"Description: {description or 'N/A'}\n\n"
        f"— nothing"
    )
    return subject, body


def build_payment_declined(amount_minor: int, currency: str, decimal_places: int, failure_reason: str | None) -> tuple[str, str]:
    amount_display = format_minor(amount_minor, decimal_places)
    subject = f"Payment declined: {currency} {amount_display}"
    body = (
        f"A payment attempt of {currency} {amount_display} was declined.\n"
        f"Reason: {failure_reason or 'unknown'}\n\n"
        f"— nothing"
    )
    return subject, body


def build_refund_confirmation(amount_minor: int, currency: str, decimal_places: int) -> tuple[str, str]:
    amount_display = format_minor(amount_minor, decimal_places)
    subject = f"Refund processed: {currency} {amount_display}"
    body = (
        f"A refund of {currency} {amount_display} has been processed.\n\n"
        f"— nothing"
    )
    return subject, body


def build_payout_paid(amount_minor: int, currency: str, decimal_places: int) -> tuple[str, str]:
    amount_display = format_minor(amount_minor, decimal_places)
    subject = f"Payout sent: {currency} {amount_display}"
    body = (
        f"Your payout of {currency} {amount_display} has been sent to your settlement bank account.\n\n"
        f"— nothing"
    )
    return subject, body