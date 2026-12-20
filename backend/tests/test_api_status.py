"""
API status page (issue #5): component health, maintenance windows, and API call counts for
merchants (their own calls) and admins (the whole platform).
"""

import time
import uuid
from datetime import datetime, timedelta, timezone

from app.core.database import SessionLocal
from app.core.redis import redis_client
from app.models.audit import ApiLog
from app.repositories.admin_repository import AdminRepository
from app.services.api_status_service import HEARTBEAT_KEY
from app.workers.status_tasks import worker_heartbeat_task
from tests.support import TEST_CARD, create_intent, create_merchant

MERCHANT_STATUS = "/api/v1/dashboard/api-status"
ADMIN_STATUS = "/api/v1/admin/api-status"


def _components(body: dict) -> dict:
    return {c["key"]: c for c in body["health"]["components"]}


def _insert_logs(count: int, status_code: int, created_at: datetime | None = None, **fields):
    db = SessionLocal()
    try:
        for _ in range(count):
            log = ApiLog(method="GET", path="/api/v1/payments/payment-intents", status_code=status_code, latency_ms=12.0, **fields)
            if created_at is not None:
                log.created_at = created_at
            db.add(log)
        db.commit()
    finally:
        db.close()


# ---------- health ----------

def test_everything_operational_when_the_worker_has_a_fresh_heartbeat(api, merchant):
    worker_heartbeat_task()  # what Celery Beat runs every 30s

    body = api.get(MERCHANT_STATUS, headers=merchant.dashboard()).json()

    assert body["health"]["status"] == "operational"
    assert {key: c["status"] for key, c in _components(body).items()} == {
        "api": "operational",
        "database": "operational",
        "redis": "operational",
        "worker": "operational",
    }
    assert _components(body)["database"]["latency_ms"] is not None


def test_missing_worker_heartbeat_shows_background_jobs_down(api, merchant):
    body = api.get(MERCHANT_STATUS, headers=merchant.dashboard()).json()

    worker = _components(body)["worker"]
    assert worker["status"] == "down"
    assert "Webhooks and payouts are paused" in worker["detail"]
    assert body["health"]["status"] == "degraded"  # payments still work without the worker


def test_stale_worker_heartbeat_says_when_it_was_last_seen(api, merchant):
    redis_client.set(HEARTBEAT_KEY, time.time() - 600)

    worker = _components(api.get(MERCHANT_STATUS, headers=merchant.dashboard()).json())["worker"]

    assert worker["status"] == "down"
    assert "10 min ago" in worker["detail"]


def test_api_is_degraded_when_many_recent_requests_fail_server_side(api, merchant):
    worker_heartbeat_task()
    _insert_logs(18, 200)
    _insert_logs(7, 500)

    body = api.get(MERCHANT_STATUS, headers=merchant.dashboard()).json()

    assert _components(body)["api"]["status"] == "degraded"
    assert body["health"]["status"] == "degraded"


def test_upcoming_maintenance_is_listed(api, merchant):
    db = SessionLocal()
    try:
        starts = datetime.now(timezone.utc) + timedelta(days=1)
        AdminRepository(db).create_window("Database upgrade", None, starts, starts + timedelta(hours=1), None)
    finally:
        db.close()

    body = api.get(MERCHANT_STATUS, headers=merchant.dashboard()).json()

    assert [w["title"] for w in body["maintenance"]] == ["Database upgrade"]


# ---------- merchant usage ----------

def test_merchant_sees_only_its_own_api_key_calls(api, merchant):
    other = create_merchant()
    create_intent(api, merchant.key("sk_test"), 5_000)
    create_intent(api, merchant.key("sk_test"), 5_000)
    api.get(f"/api/v1/payments/payment-intents/{uuid.uuid4()}", headers=merchant.key("sk_test"))  # 404
    api.post("/api/v1/checkout/payment-methods", json=TEST_CARD, headers=merchant.key("pk_test"))  # browser call
    api.get("/api/v1/dashboard/payment-intents", headers=merchant.dashboard())  # dashboard click: not an API call
    create_intent(api, other.key("sk_test"), 5_000)

    usage = api.get(MERCHANT_STATUS, headers=merchant.dashboard()).json()["usage"]

    assert usage["total_calls"] == 4
    assert (usage["test_calls"], usage["live_calls"]) == (4, 0)
    assert (usage["client_errors"], usage["server_errors"]) == (1, 0)
    assert usage["p50_latency_ms"] is not None and usage["p95_latency_ms"] >= usage["p50_latency_ms"]


def test_live_and_test_calls_are_counted_separately(api, live_merchant):
    create_intent(api, live_merchant.key("sk_live"), 5_000)
    create_intent(api, live_merchant.key("sk_test"), 5_000)
    api.post("/api/v1/checkout/payment-methods", json=TEST_CARD, headers=live_merchant.key("pk_live"))

    usage = api.get(MERCHANT_STATUS, headers=live_merchant.dashboard()).json()["usage"]

    assert (usage["live_calls"], usage["test_calls"]) == (2, 1)


def test_series_has_a_bucket_for_every_hour_or_day_including_empty_ones(api, merchant):
    create_intent(api, merchant.key("sk_test"), 5_000)
    two_days_ago = datetime.now(timezone.utc) - timedelta(days=2)
    _insert_logs(3, 200, created_at=two_days_ago, merchant_id=merchant.id, api_key_type="sk_test")

    day = api.get(MERCHANT_STATUS, headers=merchant.dashboard()).json()["usage"]
    week = api.get(MERCHANT_STATUS, params={"range": "7d"}, headers=merchant.dashboard()).json()["usage"]

    assert len(day["series"]) == 24 and day["series"][-1]["calls"] == 1
    assert day["total_calls"] == sum(point["calls"] for point in day["series"]) == 1  # the old calls are outside 24h
    assert len(week["series"]) == 7
    assert week["total_calls"] == sum(point["calls"] for point in week["series"]) == 4


def test_top_endpoints_group_calls_to_the_same_route_with_different_ids(api, merchant):
    for _ in range(2):
        api.get(f"/api/v1/payments/payment-intents/{uuid.uuid4()}", headers=merchant.key("sk_test"))
    create_intent(api, merchant.key("sk_test"), 5_000)

    endpoints = api.get(MERCHANT_STATUS, headers=merchant.dashboard()).json()["usage"]["top_endpoints"]

    assert endpoints[0] == {"method": "GET", "path": "/api/v1/payments/payment-intents/{id}", "calls": 2, "failed": 2}
    assert endpoints[1]["path"] == "/api/v1/payments/payment-intents" and endpoints[1]["calls"] == 1


def test_unknown_range_is_rejected(api, merchant):
    assert api.get(MERCHANT_STATUS, params={"range": "1y"}, headers=merchant.dashboard()).status_code == 422


# ---------- admin ----------

def test_admin_sees_platform_totals_and_busiest_merchants(api, merchant, admin_headers):
    other = create_merchant()
    for _ in range(3):
        create_intent(api, other.key("sk_test"), 5_000)
    create_intent(api, merchant.key("sk_test"), 5_000)

    body = api.get(ADMIN_STATUS, headers=admin_headers).json()

    assert body["usage"]["total_calls"] == 4
    assert [(m["merchant_id"], m["calls"]) for m in body["top_merchants"]] == [(str(other.id), 3), (str(merchant.id), 1)]
    assert body["top_merchants"][0]["business_name"] == "Test Shop"


def test_platform_status_is_admin_only(api, merchant):
    assert api.get(ADMIN_STATUS, headers=merchant.dashboard()).status_code == 403
    assert api.get(ADMIN_STATUS, headers=merchant.key("sk_test")).status_code == 401
