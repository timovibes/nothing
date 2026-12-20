"""
API status: live health checks for each system component, plus API call volume aggregated
from api_logs. Merchants see their own calls; admins see the whole platform. Only calls made
with an API key count as API calls: dashboard (JWT) requests are logged but not counted.
"""

import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, desc, func, text
from sqlalchemy.orm import Session

from app.core.redis import redis_client
from app.models.audit import ApiLog
from app.models.merchant import ApiKeyType, Merchant
from app.repositories.admin_repository import AdminRepository

# Worker heartbeat: written by a Celery Beat task every 30s (app/workers/status_tasks.py)
HEARTBEAT_KEY = "status:worker_heartbeat"
WORKER_STALE_AFTER_SECONDS = 120

# The API counts as degraded when enough recent requests fail on our side
API_HEALTH_WINDOW = timedelta(minutes=15)
API_DEGRADED_SERVER_ERROR_RATE = 0.05
API_DEGRADED_MIN_REQUESTS = 20  # don't flag 1 failure out of 3 requests

TOP_N = 5
LIVE_KEY_TYPES = [ApiKeyType.LIVE_SECRET.value, ApiKeyType.LIVE_PUBLIC.value]
UUID_REGEX = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"

RANGES = {
    "24h": ("hour", 24, timedelta(hours=1)),
    "7d": ("day", 7, timedelta(days=1)),
}


def record_heartbeat() -> float:
    now = time.time()
    # Expires long after it counts as stale, so a dead worker shows "last seen" for a while
    redis_client.set(HEARTBEAT_KEY, now, ex=3600)
    return now


def _describe_age(seconds: float) -> str:
    if seconds < 90:
        return f"{int(seconds)}s ago"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    return f"{seconds / 3600:.1f} h ago"


class ApiStatusService:
    def __init__(self, db: Session):
        self.db = db

    # ---------- health ----------

    def health(self) -> dict:
        database = self._check_database()
        redis = self._check_redis()
        worker = self._check_worker(redis_ok=redis["status"] == "operational")
        api = self._check_api(database_ok=database["status"] == "operational")
        components = [api, database, redis, worker]

        if database["status"] == "down" or redis["status"] == "down":
            overall = "down"  # payments themselves can't be processed
        elif any(c["status"] != "operational" for c in components):
            overall = "degraded"
        else:
            overall = "operational"

        return {"status": overall, "checked_at": datetime.now(timezone.utc), "components": components}

    def _check_database(self) -> dict:
        component = {"key": "database", "name": "Database"}
        start = time.perf_counter()
        try:
            self.db.execute(text("SELECT 1"))
        except Exception:
            self.db.rollback()
            return {**component, "status": "down", "detail": "Not responding. Payments can't be processed."}
        latency = (time.perf_counter() - start) * 1000
        return {**component, "status": "operational", "detail": "Responding", "latency_ms": round(latency, 1)}

    def _check_redis(self) -> dict:
        component = {"key": "redis", "name": "Cache & job queue"}
        start = time.perf_counter()
        try:
            redis_client.ping()
        except Exception:
            return {**component, "status": "down", "detail": "Not responding. Fraud checks and background jobs are affected."}
        latency = (time.perf_counter() - start) * 1000
        return {**component, "status": "operational", "detail": "Responding", "latency_ms": round(latency, 1)}

    def _check_worker(self, redis_ok: bool) -> dict:
        component = {"key": "worker", "name": "Background jobs"}
        if not redis_ok:
            return {**component, "status": "down", "detail": "Unreachable: the job queue (Redis) is down."}
        raw = redis_client.get(HEARTBEAT_KEY)
        if raw is None:
            return {
                **component,
                "status": "down",
                "detail": "No heartbeat from the worker. Webhooks and payouts are paused until it runs.",
            }
        age = max(0.0, time.time() - float(raw))
        if age > WORKER_STALE_AFTER_SECONDS:
            return {
                **component,
                "status": "down",
                "detail": f"Last heartbeat {_describe_age(age)}. Webhooks and payouts are paused.",
            }
        return {**component, "status": "operational", "detail": f"Last heartbeat {_describe_age(age)}"}

    def _check_api(self, database_ok: bool) -> dict:
        component = {"key": "api", "name": "API"}
        if not database_ok:
            return {**component, "status": "degraded", "detail": "Responding, but request history is unavailable."}

        since = datetime.now(timezone.utc) - API_HEALTH_WINDOW
        total, server_errors, median = self.db.query(
            func.count(ApiLog.id),
            func.count(ApiLog.id).filter(ApiLog.status_code >= 500),
            func.percentile_cont(0.5).within_group(ApiLog.latency_ms),
        ).filter(ApiLog.created_at >= since).one()

        latency = round(float(median), 1) if median is not None else None
        if total >= API_DEGRADED_MIN_REQUESTS and server_errors / total >= API_DEGRADED_SERVER_ERROR_RATE:
            rate = server_errors / total * 100
            return {
                **component,
                "status": "degraded",
                "detail": f"{rate:.0f}% of requests in the last 15 min failed with a server error.",
                "latency_ms": latency,
            }
        return {**component, "status": "operational", "detail": "Responding normally", "latency_ms": latency}

    # ---------- usage ----------

    def _window(self, range_: str) -> tuple[str, list[datetime]]:
        unit, count, step = RANGES[range_]
        now = datetime.now(timezone.utc)
        current = now.replace(minute=0, second=0, microsecond=0)
        if unit == "day":
            current = current.replace(hour=0)
        buckets = [current - step * i for i in range(count - 1, -1, -1)]
        return unit, buckets

    def usage(self, range_: str, merchant_id: uuid.UUID | None = None) -> dict:
        unit, buckets = self._window(range_)
        conditions = [ApiLog.api_key_type.isnot(None), ApiLog.created_at >= buckets[0]]
        if merchant_id is not None:
            conditions.append(ApiLog.merchant_id == merchant_id)
        failed = func.count(ApiLog.id).filter(ApiLog.status_code >= 400)

        total, live, client_errors, server_errors, p50, p95 = self.db.query(
            func.count(ApiLog.id),
            func.count(ApiLog.id).filter(ApiLog.api_key_type.in_(LIVE_KEY_TYPES)),
            func.count(ApiLog.id).filter(and_(ApiLog.status_code >= 400, ApiLog.status_code < 500)),
            func.count(ApiLog.id).filter(ApiLog.status_code >= 500),
            func.percentile_cont(0.5).within_group(ApiLog.latency_ms),
            func.percentile_cont(0.95).within_group(ApiLog.latency_ms),
        ).filter(*conditions).one()

        # Bucket in UTC regardless of the database session's time zone
        bucket = func.date_trunc(unit, func.timezone("UTC", ApiLog.created_at)).label("bucket")
        rows = self.db.query(bucket, func.count(ApiLog.id), failed).filter(*conditions).group_by(bucket).all()
        counts = {row[0]: (row[1], row[2]) for row in rows}
        series = []
        for start in buckets:  # every bucket, including empty ones, so the chart has no gaps
            calls, failed_calls = counts.get(start.replace(tzinfo=None), (0, 0))
            series.append({"bucket_start": start, "calls": calls, "failed": failed_calls})

        endpoint = func.regexp_replace(ApiLog.path, UUID_REGEX, "{id}", "g").label("endpoint")
        calls = func.count(ApiLog.id).label("calls")
        endpoint_rows = (
            self.db.query(ApiLog.method, endpoint, calls, failed)
            .filter(*conditions)
            .group_by(ApiLog.method, endpoint)
            .order_by(desc("calls"), "endpoint", ApiLog.method)
            .limit(TOP_N)
            .all()
        )

        return {
            "range": range_,
            "total_calls": total,
            "live_calls": live,
            "test_calls": total - live,
            "client_errors": client_errors,
            "server_errors": server_errors,
            "p50_latency_ms": round(float(p50), 1) if p50 is not None else None,
            "p95_latency_ms": round(float(p95), 1) if p95 is not None else None,
            "series": series,
            "top_endpoints": [
                {"method": row[0], "path": row[1], "calls": row[2], "failed": row[3]} for row in endpoint_rows
            ],
        }

    def top_merchants(self, range_: str) -> list[dict]:
        _, buckets = self._window(range_)
        calls = func.count(ApiLog.id).label("calls")
        rows = (
            self.db.query(Merchant.id, Merchant.business_name, calls, func.count(ApiLog.id).filter(ApiLog.status_code >= 400))
            .join(Merchant, Merchant.id == ApiLog.merchant_id)
            .filter(ApiLog.api_key_type.isnot(None), ApiLog.created_at >= buckets[0])
            .group_by(Merchant.id, Merchant.business_name)
            .order_by(desc("calls"), Merchant.business_name)
            .limit(TOP_N)
            .all()
        )
        return [{"merchant_id": r[0], "business_name": r[1], "calls": r[2], "failed": r[3]} for r in rows]

    # ---------- page payloads ----------

    def merchant_status(self, merchant_id: uuid.UUID, range_: str) -> dict:
        return {
            "health": self.health(),
            "maintenance": AdminRepository(self.db).list_current_and_upcoming_windows(),
            "usage": self.usage(range_, merchant_id),
        }

    def platform_status(self, range_: str) -> dict:
        return {
            "health": self.health(),
            "maintenance": AdminRepository(self.db).list_current_and_upcoming_windows(),
            "usage": self.usage(range_),
            "top_merchants": self.top_merchants(range_),
        }
