"""
Money arithmetic: which currencies can be charged and what a payment costs the merchant.

Fees are worked out with Decimal and rounded half up to a whole minor unit, never with floats.
A merchant's own pricing plan for a currency overrides the platform default for it.
"""

import uuid
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.money import format_minor
from app.core.unit_of_work import unit_of_work
from app.models.currency import Currency, PricingPlan
from app.models.merchant import Merchant
from app.repositories.pricing_repository import PricingRepository

BASIS_POINTS = Decimal(10_000)


def calculate_fee(amount_minor: int, percentage_bps: int, fixed_fee_minor: int) -> int:
    """percentage_bps basis points of the amount, rounded half up to a whole minor unit, plus the fixed fee."""
    percentage = (Decimal(amount_minor) * Decimal(percentage_bps) / BASIS_POINTS).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(percentage) + fixed_fee_minor


@dataclass(frozen=True)
class Fee:
    amount_minor: int
    percentage_bps: int
    fixed_fee_minor: int

    def describe(self, currency: Currency) -> str:
        percent = (Decimal(self.percentage_bps) / 100).normalize()
        return f"{percent:f}% + {currency.code} {format_minor(self.fixed_fee_minor, currency.decimal_places)}"


class PricingService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = PricingRepository(db)

    def enabled_currency(self, code: str) -> Currency:
        """The currency for a new payment or merchant. Unknown and disabled currencies are a 422."""
        currency = self.repo.get_currency(code)
        if currency is None or not currency.is_enabled:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Currency '{code.upper()}' is not supported",
            )
        return currency

    def plan_for(self, merchant_id: uuid.UUID, currency: str) -> PricingPlan:
        plan = self.repo.get_merchant_plan(merchant_id, currency) or self.repo.get_default_plan(currency)
        if plan is None:
            raise RuntimeError(f"No pricing plan for {currency}: every currency needs a default plan")
        return plan

    def fee_for(self, merchant_id: uuid.UUID, currency: str, amount_minor: int) -> Fee:
        plan = self.plan_for(merchant_id, currency)
        return Fee(calculate_fee(amount_minor, plan.percentage_bps, plan.fixed_fee_minor), plan.percentage_bps, plan.fixed_fee_minor)

    def check_charge(self, merchant_id: uuid.UUID, currency_code: str, amount_minor: int) -> Currency:
        """
        Refuses a charge the platform can't take, with a 422 the merchant can act on: a currency
        that isn't enabled, an amount outside the currency's limits, or one the fee would eat.
        """
        currency = self.enabled_currency(currency_code)
        if amount_minor < currency.min_charge_minor:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Amount must be at least {currency.code} {format_minor(currency.min_charge_minor, currency.decimal_places)} "
                    f"({currency.min_charge_minor} in minor units)"
                ),
            )
        if amount_minor > currency.max_charge_minor:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Amount must be at most {currency.code} {format_minor(currency.max_charge_minor, currency.decimal_places)} "
                    f"({currency.max_charge_minor} in minor units)"
                ),
            )
        fee = self.fee_for(merchant_id, currency.code, amount_minor)
        if fee.amount_minor >= amount_minor:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Amount is too small: the fee ({fee.describe(currency)} = {fee.amount_minor} in minor units) "
                    "would be the whole payment"
                ),
            )
        return currency

    # ---------- plans, for the dashboard and admins ----------

    def plans_for_merchant(self, merchant_id: uuid.UUID) -> list[dict]:
        """The fee the merchant pays in every enabled currency: their own plan where they have one."""
        custom = {plan.currency: plan for plan in self.repo.list_merchant_plans(merchant_id)}
        defaults = {plan.currency: plan for plan in self.repo.list_default_plans()}
        plans = []
        for currency in self.repo.list_currencies():
            plan = custom.get(currency.code) or defaults.get(currency.code)
            if plan is not None:
                plans.append({
                    "currency": currency.code,
                    "percentage_bps": plan.percentage_bps,
                    "fixed_fee_minor": plan.fixed_fee_minor,
                    "is_custom": currency.code in custom,
                })
        return plans

    def set_merchant_plan(self, merchant_id: uuid.UUID, currency_code: str, percentage_bps: int, fixed_fee_minor: int) -> list[dict]:
        """
        Applies to payments confirmed from now on; a payment already confirmed keeps the fee fixed then.
        Payments too small to cover the new fee are refused when they are created or confirmed.
        """
        currency = self.enabled_currency(currency_code)
        with unit_of_work(self.db):
            self.require_merchant(merchant_id)
            self.repo.set_merchant_plan(merchant_id, currency.code, percentage_bps, fixed_fee_minor)
        return self.plans_for_merchant(merchant_id)

    def reset_merchant_plan(self, merchant_id: uuid.UUID, currency_code: str) -> list[dict]:
        """Back to the platform default for that currency."""
        with unit_of_work(self.db):
            self.require_merchant(merchant_id)
            self.repo.delete_merchant_plan(merchant_id, currency_code.upper())
        return self.plans_for_merchant(merchant_id)

    def require_merchant(self, merchant_id: uuid.UUID):
        if self.db.get(Merchant, merchant_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Merchant not found")
