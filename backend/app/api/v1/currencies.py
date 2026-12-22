"""
The currencies a payment can be made in, with each one's decimal places and charge limits.
Public reference data: no key needed, so integrations can validate amounts up front.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.repositories.pricing_repository import PricingRepository
from app.schemas.pricing import CurrencyResponse

router = APIRouter(prefix="/api/v1/currencies", tags=["currencies"])


@router.get("", response_model=list[CurrencyResponse])
def list_currencies(db: Session = Depends(get_db)):
    return PricingRepository(db).list_currencies()
