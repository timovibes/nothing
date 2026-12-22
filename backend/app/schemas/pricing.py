from pydantic import BaseModel, Field


class CurrencyResponse(BaseModel):
    code: str
    name: str
    decimal_places: int
    min_charge_minor: int
    max_charge_minor: int

    model_config = {"from_attributes": True}


class PricingPlanResponse(BaseModel):
    """The fee a merchant pays in one currency: percentage_bps of the amount (290 = 2.9%) plus fixed_fee_minor."""

    currency: str
    percentage_bps: int
    fixed_fee_minor: int
    is_custom: bool = Field(description="True if this merchant has its own plan, false if it's the platform default")


class PricingPlanSetRequest(BaseModel):
    percentage_bps: int = Field(ge=0, le=10_000, description="Basis points of the amount: 290 = 2.9%")
    fixed_fee_minor: int = Field(ge=0, le=1_000_000_000, description="Fixed fee per payment, in the currency's minor units")
