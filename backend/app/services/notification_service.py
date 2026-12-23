"""
builds the subject/body for each notification type and sends it through the email
adapter once the transaction that triggered it commits, recording the outcome regardless
of success or failure.
"""

import logging
import uuid

from sqlalchemy.orm import Session

from app.core.money import format_minor
from app.core.unit_of_work import after_commit, unit_of_work
from app.models.notification import NotificationType, NotificationStatus
from app.repositories.identity_repository import IdentityRepository
from app.repositories.notification_repository import NotificationRepository
from app.services.email_adapter import get_email_adapter

logger = logging.getLogger(__name__)

# An alert lists this many problems; the admin portal has them all
ALERT_PROBLEM_LIMIT = 20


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

    def alert_admins(self, subject: str, body: str) -> None:
        """
        Emails every active admin once the current unit of work commits. Not stored as a
        notification: those belong to a merchant, who can read them through the API.
        """
        recipients = [admin.email for admin in IdentityRepository(self.db).list_active_admins()]
        if not recipients:
            logger.error("no active admin to send this alert to: %s", subject)
            return

        def deliver():
            for email in recipients:
                result = self.email_adapter.send(to_email=email, subject=subject, body=body)
                if not result.success:
                    logger.error("could not send the alert %r to %s: %s", subject, email, result.error_message)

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


def build_ledger_mismatch_alert(problems: list[str], frozen_merchants: list[str]) -> tuple[str, str]:
    count = f"{len(problems)} mismatch{'es' if len(problems) != 1 else ''}"
    listed = "\n".join(f"- {problem}" for problem in problems[:ALERT_PROBLEM_LIMIT])
    if len(problems) > ALERT_PROBLEM_LIMIT:
        listed += f"\n- and {len(problems) - ALERT_PROBLEM_LIMIT} more"

    if frozen_merchants:
        subject = f"Payouts frozen: the ledger check found {count}"
        what_now = (
            f"Payouts are frozen for: {', '.join(frozen_merchants)}.\n"
            "Payments and refunds keep working, and payouts already on their way are not stopped.\n\n"
            "Find out which side is wrong and correct it, then unfreeze the payouts under\n"
            "Reconciliation in the admin portal. They stay frozen until the books add up."
        )
    else:
        subject = f"The ledger check found {count}"
        what_now = "No payouts were frozen. Only a mismatch in a merchant's live money does that."
    body = f"The ledger check found {count}:\n\n{listed}\n\n{what_now}\n\n— nothing"
    return subject, body
