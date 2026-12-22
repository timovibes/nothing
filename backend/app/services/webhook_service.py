"""
the core webhook logic — registering endpoints, fanning an event out to every subscribed
endpoint as a delivery, HMAC-signing and sending each attempt, and scheduling retries on
failure using the compressed backoff schedule.
"""

import hashlib
import hmac
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.unit_of_work import require_unit_of_work, unit_of_work
from app.models.webhook import WebhookDeliveryStatus
from app.repositories.webhook_repository import WebhookRepository
from app.schemas.webhook import WebhookEndpointCreateRequest

# Compressed backoff schedule for local testing: 10s, 1min, 5min, 30min, then exhausted.
RETRY_SCHEDULE_SECONDS = [10, 60, 300, 1800]
DELIVERY_TIMEOUT_SECONDS = 5.0


class WebhookService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = WebhookRepository(db)

    def register_endpoint(self, merchant_id: uuid.UUID, payload: WebhookEndpointCreateRequest):
        signing_secret = "whsec_" + secrets.token_urlsafe(32)
        with unit_of_work(self.db):
            return self.repo.create_endpoint(
                merchant_id=merchant_id,
                url=str(payload.url),
                signing_secret=signing_secret,
                subscribed_events=payload.subscribed_events,
            )

    def list_endpoints(self, merchant_id: uuid.UUID):
        return self.repo.list_endpoints_for_merchant(merchant_id)

    def list_deliveries(self, merchant_id: uuid.UUID, *, livemode: bool):
        return self.repo.list_deliveries_for_merchant(merchant_id, livemode=livemode)

    def emit_event(self, merchant_id: uuid.UUID, event_type: str, payload: dict, *, livemode: bool) -> uuid.UUID:
        """
        Called from other services (payments, refunds, settlements) the moment something
        webhook-worthy happens. Creates the event record and one pending delivery per
        subscribed endpoint. Actual HTTP sending happens separately (via Celery task),
        so a slow/down merchant endpoint never blocks the request that triggered this.

        Runs inside the caller's unit of work: the event is stored if and only if the change
        it announces is.
        """
        require_unit_of_work(self.db)
        event = self.repo.create_event(merchant_id, event_type, payload, livemode=livemode)

        endpoints = self.repo.list_active_endpoints_for_event(merchant_id, event_type)
        delivery_ids = []
        for endpoint in endpoints:
            delivery = self.repo.create_delivery(event.id, endpoint.id)
            delivery_ids.append(delivery.id)

        return delivery_ids

    def _sign_payload(self, secret: str, raw_body: str) -> str:
        return hmac.new(secret.encode(), raw_body.encode(), hashlib.sha256).hexdigest()

    def attempt_delivery(self, delivery_id: uuid.UUID) -> WebhookDeliveryStatus:
        """
        Performs one actual HTTP delivery attempt: signs the payload, POSTs it,
        logs the raw request/response, and schedules the next retry on failure
        using RETRY_SCHEDULE_SECONDS. Marks EXHAUSTED once all retries are used.
        """
        delivery = self.repo.get_delivery(delivery_id)
        if delivery is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Webhook delivery not found")

        event = delivery.webhook_event
        endpoint = delivery.webhook_endpoint

        body_dict = {
            "id": str(event.id),
            "type": event.event_type,
            "livemode": event.livemode,
            "created_at": event.created_at.isoformat(),
            "data": event.payload,
        }
        raw_body = json.dumps(body_dict, default=str)
        signature = self._sign_payload(endpoint.signing_secret, raw_body)

        response_status_code = None
        response_body = None
        error_message = None
        succeeded = False

        try:
            with httpx.Client(timeout=DELIVERY_TIMEOUT_SECONDS) as client:
                response = client.post(
                    endpoint.url,
                    content=raw_body,
                    headers={
                        "Content-Type": "application/json",
                        "X-PayFlow-Signature": signature,
                        "X-PayFlow-Event-Type": event.event_type,
                    },
                )
            response_status_code = response.status_code
            response_body = response.text[:2000]
            succeeded = 200 <= response.status_code < 300
        except httpx.RequestError as e:
            error_message = str(e)[:1000]

        if succeeded:
            new_status, next_retry_at = WebhookDeliveryStatus.SUCCEEDED, None
        elif delivery.attempt_count < len(RETRY_SCHEDULE_SECONDS):
            # Failed with retries left. attempt_count is 0-based: this attempt is attempt_count+1.
            delay_seconds = RETRY_SCHEDULE_SECONDS[delivery.attempt_count]
            new_status = WebhookDeliveryStatus.FAILED
            next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        else:
            new_status, next_retry_at = WebhookDeliveryStatus.EXHAUSTED, None

        # The log of this attempt and the delivery's new state are stored together
        with unit_of_work(self.db):
            self.repo.create_log(
                webhook_delivery_id=delivery.id,
                request_body=raw_body,
                response_status_code=response_status_code,
                response_body=response_body,
                error_message=error_message,
            )
            self.repo.update_delivery_result(
                delivery,
                status=new_status,
                response_status_code=response_status_code,
                next_retry_at=next_retry_at,
            )
        return new_status

    def process_due_deliveries(self) -> list[uuid.UUID]:
        due = self.repo.get_due_deliveries()
        processed = []
        for delivery in due:
            self.attempt_delivery(delivery.id)
            processed.append(delivery.id)
        return processed