"""
Importing any model, as in `from app.models.payment import PaymentIntent`, runs this file
first, so every model is registered with SQLAlchemy whichever entry point loaded the app:
the web server, a Celery worker or a one-off script. Relationships name other models as
strings ("Customer"), which only resolve once those models are registered too.

A new model module must be added here.
"""

from app.models import (  # noqa: F401
    admin,
    audit,
    currency,
    customer,
    fraud,
    identity,
    ledger,
    merchant,
    notification,
    payment,
    reconciliation,
    refund,
    settlement,
    webhook,
)
