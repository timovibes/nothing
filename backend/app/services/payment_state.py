"""
the allowed status changes of a payment intent, in one place. Every status change goes
through PaymentRepository.transition(), which checks this table and then updates the row
only if it still has the status that was read (compare-and-set), so two requests racing on
the same intent can never both move it.
"""

import uuid

from app.models.payment import PaymentIntentStatus as Status


class PaymentIntentStateMachine:
    TRANSITIONS: dict[Status, frozenset[Status]] = {
        Status.REQUIRES_PAYMENT_METHOD: frozenset({Status.PROCESSING, Status.DECLINED}),
        Status.REQUIRES_CONFIRMATION: frozenset({Status.PROCESSING, Status.DECLINED}),
        # processing -> processing: the processor timed out; the intent waits for the outcome
        Status.PROCESSING: frozenset({Status.PROCESSING, Status.SUCCEEDED, Status.DECLINED}),
        Status.SUCCEEDED: frozenset(),
        Status.DECLINED: frozenset(),
        Status.CANCELED: frozenset(),
    }

    @classmethod
    def can_move(cls, current: Status, wanted: Status) -> bool:
        return wanted in cls.TRANSITIONS[current]

    @classmethod
    def check(cls, intent_id: uuid.UUID, current: Status, wanted: Status) -> None:
        if not cls.can_move(current, wanted):
            raise PaymentIntentStateError(intent_id, current, wanted)


class PaymentIntentStateError(Exception):
    """The intent is not (or no longer) in a status that allows this change. Shown as a 400."""

    def __init__(self, intent_id: uuid.UUID, current: Status, wanted: Status):
        self.intent_id = intent_id
        self.current = current
        self.wanted = wanted
        super().__init__(f"payment intent {intent_id} is '{current.value}' and cannot move to '{wanted.value}'")

    @property
    def detail(self) -> str:
        return f"Payment intent is '{self.current.value}' and cannot move to '{self.wanted.value}'"
