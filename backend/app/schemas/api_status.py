"""
Response shapes for the API status page: live health of each system component, scheduled
maintenance, and API call volume (merchant-scoped on the dashboard, platform-wide for admins).
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.schemas.admin import MaintenanceWindowResponse

HealthState = Literal["operational", "degraded", "down"]
UsageRange = Literal["24h", "7d"]


class ComponentHealth(BaseModel):
    key: str  # stable id: "api", "database", "redis", "worker"
    name: str
    status: HealthState
    detail: str
    latency_ms: float | None = None


class HealthReport(BaseModel):
    status: HealthState
    checked_at: datetime
    components: list[ComponentHealth]


class UsagePoint(BaseModel):
    bucket_start: datetime  # start of the hour (24h range) or day (7d range), UTC
    calls: int
    failed: int  # 4xx + 5xx


class EndpointUsage(BaseModel):
    method: str
    path: str  # ids replaced by {id}
    calls: int
    failed: int


class UsageSummary(BaseModel):
    range: UsageRange
    total_calls: int
    live_calls: int
    test_calls: int
    client_errors: int  # 4xx: usually the caller's fault (bad input, wrong key, not found)
    server_errors: int  # 5xx: ours
    p50_latency_ms: float | None
    p95_latency_ms: float | None
    series: list[UsagePoint]
    top_endpoints: list[EndpointUsage]


class MerchantUsage(BaseModel):
    merchant_id: uuid.UUID
    business_name: str
    calls: int
    failed: int


class ApiStatusResponse(BaseModel):
    health: HealthReport
    maintenance: list[MaintenanceWindowResponse]
    usage: UsageSummary


class AdminApiStatusResponse(ApiStatusResponse):
    top_merchants: list[MerchantUsage]
