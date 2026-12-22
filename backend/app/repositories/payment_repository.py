"""
direct database queries for payment methods and payment intents.

Every lookup is scoped to a merchant and a mode. `livemode` is a required keyword: True or
False for anything an API key or dashboard asked for, None only for internal callers that
act on a row they already identified by id (an admin deciding a fraud case).
"""

import uuid

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.payment import PaymentMethod, PaymentIntent, PaymentIntentStatus
from app.services.payment_state import PaymentIntentStateError, PaymentIntentStateMachine


class PaymentRepository:
    def __init__(self, db: Session):
        self.db = db

    def _intents(self, merchant_id: uuid.UUID, *, livemode: bool | None):
        query = self.db.query(PaymentIntent).filter(PaymentIntent.merchant_id == merchant_id)
        return query if livemode is None else query.filter(PaymentIntent.livemode == livemode)

    def create_payment_method(
        self,
        merchant_id: uuid.UUID,
        token: str,
        card_brand: str,
        card_last4: str,
        exp_month: int,
        exp_year: int,
        *,
        livemode: bool,
    ) -> PaymentMethod:
        pm = PaymentMethod(
            merchant_id=merchant_id,
            token=token,
            card_brand=card_brand,
            card_last4=card_last4,
            card_exp_month=exp_month,
            card_exp_year=exp_year,
            livemode=livemode,
        )
        self.db.add(pm)
        self.db.flush()
        self.db.refresh(pm)
        return pm

    def get_payment_method(
        self, merchant_id: uuid.UUID, payment_method_id: uuid.UUID, *, livemode: bool | None
    ) -> PaymentMethod | None:
        query = self.db.query(PaymentMethod).filter(
            PaymentMethod.id == payment_method_id, PaymentMethod.merchant_id == merchant_id
        )
        if livemode is not None:
            query = query.filter(PaymentMethod.livemode == livemode)
        return query.first()

    def find_by_idempotency_key(self, merchant_id: uuid.UUID, idempotency_key: str, *, livemode: bool) -> PaymentIntent | None:
        return self._intents(merchant_id, livemode=livemode).filter(PaymentIntent.idempotency_key == idempotency_key).first()

    def create_payment_intent(
        self,
        merchant_id: uuid.UUID,
        amount_minor: int,
        currency: str,
        description: str | None,
        idempotency_key: str | None,
        customer_id: uuid.UUID | None = None,
        *,
        livemode: bool,
    ) -> PaymentIntent:
        intent = PaymentIntent(
            merchant_id=merchant_id,
            customer_id=customer_id,
            amount_minor=amount_minor,
            currency=currency,
            description=description,
            idempotency_key=idempotency_key,
            livemode=livemode,
            status=PaymentIntentStatus.REQUIRES_PAYMENT_METHOD,
        )
        self.db.add(intent)
        self.db.flush()
        self.db.refresh(intent)
        return intent

    def get_payment_intent(self, merchant_id: uuid.UUID, intent_id: uuid.UUID, *, livemode: bool | None) -> PaymentIntent | None:
        return self._intents(merchant_id, livemode=livemode).filter(PaymentIntent.id == intent_id).first()

    def lock_payment_intent(self, merchant_id: uuid.UUID, intent_id: uuid.UUID, *, livemode: bool | None) -> PaymentIntent | None:
        """
        Reads the intent with a row lock held until the transaction ends, so whatever is
        decided from its status (a refund, a fraud decision, a result) can't be raced. Lock
        order is always fraud case, then intent, then wallet.
        """
        return (
            self._intents(merchant_id, livemode=livemode)
            .filter(PaymentIntent.id == intent_id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )

    def transition(
        self,
        intent: PaymentIntent,
        status: PaymentIntentStatus,
        payment_method_id: uuid.UUID | None = None,
        failure_reason: str | None = None,
        fee_minor: int | None = None,
        processor_reference: str | None = None,
    ) -> PaymentIntent:
        """
        Moves the intent to a new status if the state machine allows it, and only if the row
        still has the status this session read. Another request that moved it first makes
        the update match no row, which raises instead of overwriting their change.
        """
        read_status = intent.status
        PaymentIntentStateMachine.check(intent.id, read_status, status)

        values = {"status": status, "failure_reason": failure_reason}
        if payment_method_id is not None:
            values["payment_method_id"] = payment_method_id
        if fee_minor is not None:
            values["fee_minor"] = fee_minor
        if processor_reference is not None:
            values["processor_reference"] = processor_reference
        result = self.db.execute(
            update(PaymentIntent)
            .where(PaymentIntent.id == intent.id, PaymentIntent.status == read_status)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            self.db.refresh(intent)
            raise PaymentIntentStateError(intent.id, intent.status, status)
        self.db.refresh(intent)
        return intent

    def list_for_merchant(self, merchant_id: uuid.UUID, *, livemode: bool, limit: int = 50) -> list[PaymentIntent]:
        return (
            self._intents(merchant_id, livemode=livemode)
            .order_by(PaymentIntent.created_at.desc())
            .limit(limit)
            .all()
        )

    def get_payment_intent_by_client_secret(
        self, intent_id: uuid.UUID, client_secret: str, *, livemode: bool
    ) -> PaymentIntent | None:
        return (
            self.db.query(PaymentIntent)
            .filter(
                PaymentIntent.id == intent_id,
                PaymentIntent.client_secret == client_secret,
                PaymentIntent.livemode == livemode,
            )
            .first()
        )
