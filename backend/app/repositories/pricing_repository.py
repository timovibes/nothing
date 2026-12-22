"""
Database access for currencies and pricing plans. Flushes, never commits: the caller's unit
of work decides when changes are saved.
"""

import uuid

from sqlalchemy.orm import Session

from app.models.currency import Currency, PricingPlan


class PricingRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_currency(self, code: str) -> Currency | None:
        return self.db.get(Currency, code.upper())

    def list_currencies(self, *, enabled_only: bool = True) -> list[Currency]:
        query = self.db.query(Currency)
        if enabled_only:
            query = query.filter(Currency.is_enabled.is_(True))
        return query.order_by(Currency.code).all()

    def get_default_plan(self, currency: str) -> PricingPlan | None:
        return (
            self.db.query(PricingPlan)
            .filter(PricingPlan.merchant_id.is_(None), PricingPlan.currency == currency)
            .one_or_none()
        )

    def get_merchant_plan(self, merchant_id: uuid.UUID, currency: str) -> PricingPlan | None:
        return (
            self.db.query(PricingPlan)
            .filter(PricingPlan.merchant_id == merchant_id, PricingPlan.currency == currency)
            .one_or_none()
        )

    def list_merchant_plans(self, merchant_id: uuid.UUID) -> list[PricingPlan]:
        return self.db.query(PricingPlan).filter(PricingPlan.merchant_id == merchant_id).all()

    def list_default_plans(self) -> list[PricingPlan]:
        return self.db.query(PricingPlan).filter(PricingPlan.merchant_id.is_(None)).all()

    def set_merchant_plan(self, merchant_id: uuid.UUID, currency: str, percentage_bps: int, fixed_fee_minor: int) -> PricingPlan:
        plan = self.get_merchant_plan(merchant_id, currency)
        if plan is None:
            plan = PricingPlan(id=uuid.uuid4(), merchant_id=merchant_id, currency=currency)
            self.db.add(plan)
        plan.percentage_bps = percentage_bps
        plan.fixed_fee_minor = fixed_fee_minor
        self.db.flush()
        return plan

    def delete_merchant_plan(self, merchant_id: uuid.UUID, currency: str) -> bool:
        plan = self.get_merchant_plan(merchant_id, currency)
        if plan is None:
            return False
        self.db.delete(plan)
        self.db.flush()
        return True
