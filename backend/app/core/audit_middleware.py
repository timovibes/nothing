"""
ASGI middleware that automatically logs every request to api_logs, and every mutating request
(POST/PUT/PATCH/DELETE) to audit_logs with a sanitized copy of the request body — applies to
the entire app with zero per-endpoint code.
"""

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from app.core.database import SessionLocal
from app.core.security import decode_access_token, hash_api_key
from app.models.audit import ActorType
from app.repositories.audit_repository import AuditRepository
from app.repositories.merchant_repository import MerchantRepository

logger = logging.getLogger(__name__)

MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Field names stripped from any logged request body — never store secrets in an audit trail
SENSITIVE_FIELDS = {"password", "card_number", "cvv", "raw_key", "refresh_token", "access_token"}

UUID_PATTERN = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def sanitize_body(data):
    if isinstance(data, dict):
        return {
            key: ("***REDACTED***" if key in SENSITIVE_FIELDS else sanitize_body(value))
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [sanitize_body(item) for item in data]
    return data


def parse_entity_from_path(path: str) -> tuple[str, uuid.UUID | None]:
    segments = [s for s in path.split("/") if s]
    entity_type = segments[2] if len(segments) > 2 else "unknown"  # segments[0]="api", [1]="v1", [2]=resource

    entity_id = None
    for segment in segments:
        if UUID_PATTERN.fullmatch(segment):
            entity_id = uuid.UUID(segment)
            break

    return entity_type, entity_id


@dataclass
class Actor:
    actor_type: ActorType
    actor_id: uuid.UUID | None = None
    merchant_id: uuid.UUID | None = None
    api_key_type: str | None = None  # "sk_test", "pk_live", ... when an API key made the call


API_KEY_PREFIXES = ("sk_test_", "sk_live_", "pk_test_", "pk_live_")


async def resolve_actor(request: Request, db) -> Actor:
    """Best-effort: who made this request. Never raises."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        return Actor(ActorType.ANONYMOUS)

    token = auth_header[len("Bearer "):]

    # Secret keys (merchant servers) and publishable keys (browser checkout) both belong to a merchant
    if token.startswith(API_KEY_PREFIXES):
        try:
            hashed = hash_api_key(token)
            repo = MerchantRepository(db)
            api_key_record = repo.get_active_key_by_hash(hashed)
            if api_key_record:
                return Actor(
                    ActorType.MERCHANT_API_KEY,
                    actor_id=api_key_record.merchant_id,
                    merchant_id=api_key_record.merchant_id,
                    api_key_type=api_key_record.key_type.value,
                )
        except Exception:
            pass
        return Actor(ActorType.ANONYMOUS)

    payload = decode_access_token(token)
    if payload:
        try:
            user_id = uuid.UUID(payload.get("sub"))
            merchant_id = uuid.UUID(payload["merchant_id"]) if payload.get("merchant_id") else None
            return Actor(ActorType.USER, actor_id=user_id, merchant_id=merchant_id)
        except (ValueError, TypeError):
            pass

    return Actor(ActorType.ANONYMOUS)


class AuditMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        start_time = time.perf_counter()

        body_bytes = b""
        if request.method in MUTATING_METHODS:
            body_bytes = await request.body()

            async def receive():
                return {"type": "http.request", "body": body_bytes}
            request._receive = receive

        response = await call_next(request)

        latency_ms = (time.perf_counter() - start_time) * 1000
        ip_address = request.client.host if request.client else None
        path = request.url.path

        if path.startswith("/docs") or path.startswith("/openapi") or path in ("/healthz", "/readyz"):
            return response

        db = SessionLocal()
        try:
            actor = await resolve_actor(request, db)

            audit_repo = AuditRepository(db)

            audit_repo.create_api_log(
                method=request.method,
                path=path,
                status_code=response.status_code,
                latency_ms=latency_ms,
                ip_address=ip_address,
                merchant_id=actor.merchant_id,
                api_key_type=actor.api_key_type,
            )

            if request.method in MUTATING_METHODS:
                entity_type, entity_id = parse_entity_from_path(path)
                parsed_body = None
                if body_bytes:
                    try:
                        parsed_body = sanitize_body(json.loads(body_bytes))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        parsed_body = None

                audit_repo.create_audit_log(
                    actor_type=actor.actor_type,
                    actor_id=actor.actor_id,
                    merchant_id=actor.merchant_id,
                    action=request.method,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    request_body=parsed_body,
                    status_code=response.status_code,
                    ip_address=ip_address,
                )
        except Exception:
            # Auditing must never break the request, but a failure here must not be silent either
            logger.exception("audit logging failed for %s %s", request.method, path)
        finally:
            db.close()

        return response