"""
the actual payment business logic — tokenizing cards, creating intents, confirming/authorizing
them through the processor adapter, idempotency handling, and manual fraud review decisions.
Every status change goes through the state machine with a compare-and-set, and the
processor is only ever called outside a database transaction, with an idempotency key.
"""
import uuid
from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.unit_of_work import unit_of_work
from app.models.fraud import FraudCaseStatus
from app.models.payment import PaymentIntentStatus
from app.repositories.payment_repository import PaymentRepository
from app.services.processor_adapter import get_processor_adapter, AuthorizationOutcome
from app.schemas.payment import TokenizeCardRequest, PaymentIntentCreateRequest
from app.services.ledger_service import LedgerService
from app.services.webhook_service import WebhookService
from app.services.notification_service import NotificationService, build_payment_receipt, build_payment_declined
from app.models.notification import NotificationType
from app.services.fraud_service import FraudService
from app.core.money import format_minor
from app.services.pricing_service import PricingService
from datetime import datetime, timedelta, timezone


IDEMPOTENCY_CONSTRAINT = "uq_payment_intents_merchant_mode_idempotency_key"


def _violated_constraint(error: IntegrityError) -> str | None:
    diag = getattr(error.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


@dataclass(frozen=True)
class _Charge:
    """What the processor needs, copied out so no database transaction stays open during the call."""

    intent_id: uuid.UUID
    amount_minor: int
    currency: str
    payment_method_token: str

    @classmethod
    def of(cls, intent, payment_method) -> "_Charge":
        return cls(intent.id, intent.amount_minor, intent.currency, payment_method.token)


class PaymentService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = PaymentRepository(db)
        self.processor = get_processor_adapter()
        self.ledger_service = LedgerService(db)
        self.webhook_service = WebhookService(db)
        self.notification_service = NotificationService(db)
        self.fraud_service = FraudService(db)
        self.pricing = PricingService(db)

    def tokenize_card(self, merchant_id: uuid.UUID, payload: TokenizeCardRequest, *, livemode: bool):
        result = self.processor.tokenize_card(
            card_number=payload.card_number,
            exp_month=payload.exp_month,
            exp_year=payload.exp_year,
            cvv=payload.cvv,
        )
        with unit_of_work(self.db):
            return self.repo.create_payment_method(
                merchant_id=merchant_id,
                token=result.token,
                card_brand=result.card_brand,
                card_last4=result.card_last4,
                exp_month=payload.exp_month,
                exp_year=payload.exp_year,
                livemode=livemode,
            )

    def create_intent(self, merchant_id: uuid.UUID, payload: PaymentIntentCreateRequest, *, livemode: bool):
        if payload.idempotency_key:
            existing = self.repo.find_by_idempotency_key(merchant_id, payload.idempotency_key, livemode=livemode)
            if existing is not None:
                return existing

        # Unsupported currency, outside the currency's limits, or too small to cover the fee: 422
        currency = self.pricing.check_charge(merchant_id, payload.currency, payload.amount_minor)

        try:
            with unit_of_work(self.db):
                return self.repo.create_payment_intent(
                    merchant_id=merchant_id,
                    amount_minor=payload.amount_minor,
                    currency=currency.code,
                    description=payload.description,
                    idempotency_key=payload.idempotency_key,
                    livemode=livemode,
                    customer_id=payload.customer_id,
                )
        except IntegrityError as error:
            # A retry with the same key raced past the lookup above and lost on the unique key.
            # The winner has committed by now (the insert waited for it), so return its intent.
            if _violated_constraint(error) != IDEMPOTENCY_CONSTRAINT:
                raise
            existing = self.repo.find_by_idempotency_key(merchant_id, payload.idempotency_key, livemode=livemode)
            if existing is None:
                raise
            return existing

    def get_intent(self, merchant_id: uuid.UUID, intent_id: uuid.UUID, *, livemode: bool | None):
        intent = self.repo.get_payment_intent(merchant_id, intent_id, livemode=livemode)
        if intent is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment intent not found")
        return intent

    def list_intents(self, merchant_id: uuid.UUID, *, livemode: bool):
        return self.repo.list_for_merchant(merchant_id, livemode=livemode)

    def confirm_intent(
        self,
        merchant_id: uuid.UUID,
        intent_id: uuid.UUID,
        payment_method_id: uuid.UUID,
        device_fingerprint: str | None = None,
        billing_country: str | None = None,
        ip_address: str | None = None,
        *,
        livemode: bool,
    ):
        """
        Three steps, so the processor is called exactly once per intent and never while a
        database transaction is open:
          A. claim: move the intent to processing (or declined, if blacklisted) with a
             compare-and-set, and record the risk assessment. A second confirm racing this
             one finds the status already changed and gets a 400.
          B. charge: call the processor with an idempotency key, outside any transaction.
          C. record: lock the intent, check it is still processing, and store the outcome
             with its ledger postings and webhook event.
        If C fails, the intent stays processing: retrying C with the same idempotency key
        returns the same processor result, so it can never charge twice.
        """
        charge = self._claim_for_confirmation(
            merchant_id, intent_id, payment_method_id, device_fingerprint, billing_country, ip_address, livemode
        )
        if charge is None:  # declined by a blacklist, or held for manual review
            return self.get_intent(merchant_id, intent_id, livemode=livemode)

        result = self._authorize(charge)
        with unit_of_work(self.db):
            intent = self._lock_intent(merchant_id, intent_id, livemode=livemode)
            return self._record_authorization(intent, result)

    def _claim_for_confirmation(
        self,
        merchant_id: uuid.UUID,
        intent_id: uuid.UUID,
        payment_method_id: uuid.UUID,
        device_fingerprint: str | None,
        billing_country: str | None,
        ip_address: str | None,
        livemode: bool,
    ) -> "_Charge | None":
        with unit_of_work(self.db):
            intent = self.get_intent(merchant_id, intent_id, livemode=livemode)

            if intent.status != PaymentIntentStatus.REQUIRES_PAYMENT_METHOD:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Cannot confirm a payment intent in status '{intent.status.value}'",
                )

            # Same mode as the intent: a test card can never pay a live intent
            payment_method = self.repo.get_payment_method(merchant_id, payment_method_id, livemode=livemode)
            if payment_method is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment method not found")

            # --- Fraud gate: hard blacklist check, BEFORE authorization ever runs ---
            card_fingerprint = self.fraud_service.card_fingerprint(
                payment_method.card_last4, payment_method.card_exp_month, payment_method.card_exp_year
            )
            block_reason = self.fraud_service.check_blacklists(merchant_id, card_fingerprint, ip_address)
            if block_reason:
                self.repo.transition(intent, PaymentIntentStatus.DECLINED, failure_reason=block_reason)
                return None

            # The fee is fixed now, before the card is charged, so a pricing change while the
            # processor works can't leave a charged payment that the ledger can't post
            fee = self.pricing.fee_for(merchant_id, intent.currency, intent.amount_minor)
            if fee.amount_minor >= intent.amount_minor:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Amount is too small: the fee ({fee.amount_minor} in minor units) would be the whole payment",
                )

            # Claim the intent before anything else is written: the loser of a race stops here
            self.repo.transition(
                intent, PaymentIntentStatus.PROCESSING, payment_method_id=payment_method.id, fee_minor=fee.amount_minor
            )

            # --- Risk scoring: soft gate, may route to manual review instead of processing ---
            velocity_exceeded = self.fraud_service.check_velocity(payment_method.token)

            has_customer = intent.customer_id is not None
            customer_is_new = False
            if has_customer and intent.customer is not None:
                age_seconds = (datetime.now(timezone.utc) - intent.customer.created_at).total_seconds()
                customer_is_new = age_seconds < 3600

            billing_country_mismatch = bool(
                billing_country and intent.merchant and billing_country.upper() != intent.merchant.country.upper()
            )

            score, requires_review = self.fraud_service.assess_and_maybe_flag(
                payment_intent_id=intent.id,
                merchant_id=merchant_id,
                amount_minor=intent.amount_minor,
                has_customer=has_customer,
                customer_is_new=customer_is_new,
                velocity_exceeded=velocity_exceeded,
                billing_country_mismatch=billing_country_mismatch,
                device_fingerprint=device_fingerprint,
                ip_address=ip_address,
            )

            if requires_review:
                # Held for manual review — do NOT call the processor. An admin resolves this
                # through decide_fraud_case below.
                return None
            return _Charge.of(intent, payment_method)

    def _authorize(self, charge: "_Charge"):
        # One attempt per intent until Phase 2 lets a declined intent be retried with another card
        return self.processor.authorize(
            amount_minor=charge.amount_minor,
            currency=charge.currency,
            payment_method_token=charge.payment_method_token,
            idempotency_key=f"{charge.intent_id}:1",
        )

    def _lock_intent(self, merchant_id: uuid.UUID, intent_id: uuid.UUID, *, livemode: bool | None):
        intent = self.repo.lock_payment_intent(merchant_id, intent_id, livemode=livemode)
        if intent is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment intent not found")
        return intent

    def _record_authorization(self, intent, result):
        """
        Stores a processor result on a locked, processing intent: the new status, plus for an
        approval the ledger posting, and the webhook event and email. Runs inside the caller's
        unit of work. The state machine refuses it if the intent is no longer processing.
        """
        merchant_id = intent.merchant_id
        event_payload = {
            "payment_intent_id": str(intent.id),
            "amount_minor": intent.amount_minor,
            "currency": intent.currency,
        }

        merchant_email = intent.merchant.business_email if intent.merchant else None

        reference = result.processor_reference
        if result.outcome == AuthorizationOutcome.APPROVED:
            intent = self.repo.transition(intent, PaymentIntentStatus.SUCCEEDED, processor_reference=reference)
            # Intents claimed before fees were stored on them get the merchant's current fee
            fee_minor = intent.fee_minor
            if fee_minor is None:
                fee_minor = self.pricing.fee_for(merchant_id, intent.currency, intent.amount_minor).amount_minor
            self.ledger_service.record_successful_payment(
                merchant_id=merchant_id,
                payment_intent_id=intent.id,
                amount_minor=intent.amount_minor,
                currency=intent.currency,
                fee_minor=fee_minor,
                livemode=intent.livemode,
                fee_description=f"Platform fee of {intent.currency} {format_minor(fee_minor, self._decimal_places(intent.currency))}",
            )
            self.webhook_service.emit_event(merchant_id, "payment_intent.succeeded", event_payload, livemode=intent.livemode)

            recipient = intent.customer.email if intent.customer_id and intent.customer and intent.customer.email else merchant_email
            if recipient:
                subject, body = build_payment_receipt(intent.amount_minor, intent.currency, self._decimal_places(intent.currency), intent.description)
                self.notification_service.send_notification(
                    merchant_id=merchant_id,
                    notification_type=NotificationType.PAYMENT_RECEIPT,
                    recipient_email=recipient,
                    subject=subject,
                    body=body,
                    customer_id=intent.customer_id,
                )
        elif result.outcome == AuthorizationOutcome.DECLINED:
            intent = self.repo.transition(
                intent, PaymentIntentStatus.DECLINED, failure_reason=result.failure_reason, processor_reference=reference
            )
            event_payload["failure_reason"] = result.failure_reason
            self.webhook_service.emit_event(merchant_id, "payment_intent.declined", event_payload, livemode=intent.livemode)

            recipient = intent.customer.email if intent.customer_id and intent.customer and intent.customer.email else merchant_email
            if recipient:
                subject, body = build_payment_declined(
                    intent.amount_minor, intent.currency, self._decimal_places(intent.currency), result.failure_reason
                )
                self.notification_service.send_notification(
                    merchant_id=merchant_id,
                    notification_type=NotificationType.PAYMENT_DECLINED,
                    recipient_email=recipient,
                    subject=subject,
                    body=body,
                    customer_id=intent.customer_id,
                )
        else:  # TIMEOUT: stays processing until the outcome is known (Phase 2 adds the recovery job)
            intent = self.repo.transition(
                intent, PaymentIntentStatus.PROCESSING, failure_reason=result.failure_reason, processor_reference=reference
            )

        return intent

    def decide_fraud_case(self, case_id: uuid.UUID, approved: bool, reviewed_by: uuid.UUID):
        """
        An admin's decision on a payment held for review. Only a pending case can be decided,
        once: a second decision gets a 409. An approval charges the card the same way confirm
        does (outside a transaction, same idempotency key), then stores the decision and the
        result together, so a failure in between leaves the case pending and safe to retry.
        """
        with unit_of_work(self.db):
            case = self._pending_case(self.fraud_service.get_fraud_case(case_id))
            merchant_id, intent_id = case.merchant_id, case.payment_intent_id
            charge = None
            if approved:
                # The case identifies the intent; it is decided in whichever mode it was created
                intent = self.get_intent(merchant_id, intent_id, livemode=None)
                payment_method = self.repo.get_payment_method(merchant_id, intent.payment_method_id, livemode=intent.livemode)
                charge = _Charge.of(intent, payment_method)

        result = self._authorize(charge) if approved else None

        with unit_of_work(self.db):
            case = self._pending_case(self.fraud_service.lock_fraud_case(case_id))
            intent = self._lock_intent(merchant_id, intent_id, livemode=None)
            self.fraud_service.record_decision(case, approved, reviewed_by)
            if approved:
                self._record_authorization(intent, result)
            else:
                self.repo.transition(intent, PaymentIntentStatus.DECLINED, failure_reason="manual_review_rejected")
        return case

    def _decimal_places(self, currency: str) -> int:
        return self.pricing.repo.get_currency(currency).decimal_places

    @staticmethod
    def _pending_case(case):
        if case is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Fraud case not found")
        if case.status != FraudCaseStatus.PENDING:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Fraud case was already decided: '{case.status.value}'",
            )
        return case

    def get_intent_for_checkout(self, intent_id: uuid.UUID, client_secret: str, merchant_id: uuid.UUID, *, livemode: bool):
        """
        The Checkout-page-safe lookup: requires the exact client_secret for this intent
        AND that it belongs to the merchant whose pk_ key authenticated the request.
        Returns a generic 404 either way (never reveal whether the intent exists but the
        secret was wrong, vs. it not existing at all).
        """
        intent = self.repo.get_payment_intent_by_client_secret(intent_id, client_secret, livemode=livemode)
        if intent is None or intent.merchant_id != merchant_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment intent not found")
        return intent