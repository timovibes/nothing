"""
Small helpers for amounts in minor units. Decimal only: a float can't hold every amount exactly.
"""

from decimal import Decimal


def format_minor(amount_minor: int, decimal_places: int) -> str:
    """12345 with 2 decimal places -> '123.45'; with 0 -> '12,345'; with 3 -> '12.345'."""
    major = Decimal(amount_minor).scaleb(-decimal_places)
    return f"{major:,.{decimal_places}f}"
