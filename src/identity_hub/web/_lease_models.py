"""Модели ответов раздела аренд."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from identity_hub.read.leases import LeaseGroup
from identity_hub.web._section_models import SectionResponse


class LeaseFilterResponse(SectionResponse):
    pool: str | None = None
    service: str | None = None
    holder: str | None = None


class LeaseWindowResponse(SectionResponse):
    window: str
    window_seconds: int
    acquired: int
    completed: int
    unique_identities: int
    average_seconds: float | None
    p95_seconds: float | None
    leased_seconds: float
    utilization: float | None
    eligible_identities: int
    end_reasons: dict[str, int]
    operations: dict[str, int]
    succeeded: int
    failed: int
    failure_rate: float | None
    empty_picks: int | None = None
    wait_p95_seconds: float | None = None


class LeaseSliceResponse(SectionResponse):
    value: str
    metrics: LeaseWindowResponse
    loss_above_average: bool


class LeaseChartResponse(SectionResponse):
    start: datetime
    end: datetime
    acquired: int
    lost_or_expired: int
    empty_picks: int | None = None


class LiveLeaseResponse(SectionResponse):
    lease_id: UUID
    identity_id: UUID
    service: str
    external_ref: str
    pool: str
    holder: str
    proxy_id: UUID | None
    acquired_at: datetime
    last_heartbeat_at: datetime
    heartbeat_lag_seconds: float
    heartbeat_stale: bool
    expires_at: datetime | None
    operations: dict[str, int]
    succeeded: int
    failed: int
    expired_unclosed: bool
    purpose: str | None = None
    ref: str | None = None
    hold_deadline: datetime | None = None


class LeaseDashboardResponse(SectionResponse):
    generated_at: datetime
    filters: LeaseFilterResponse
    group_by: LeaseGroup
    windows: tuple[LeaseWindowResponse, ...]
    slices: tuple[LeaseSliceResponse, ...]
    chart: tuple[LeaseChartResponse, ...]
    live: tuple[LiveLeaseResponse, ...]
    expired_unclosed: tuple[LiveLeaseResponse, ...]
    empty_pick_metrics_available: bool = False
    operation_timestamps_available: bool = False


class LeaseHistoryItemResponse(SectionResponse):
    lease_id: UUID
    identity_id: UUID
    service: str
    external_ref: str
    fencing: int
    pool: str
    holder: str
    proxy_id: UUID | None
    acquired_at: datetime
    last_heartbeat_at: datetime
    released_at: datetime | None
    duration: timedelta | None
    end_reason: str | None
    operations: dict[str, int]
    succeeded: int
    failed: int
    last_error: str | None
    expires_at: datetime | None
    purpose: str | None = None
    ref: str | None = None
    hold_deadline: datetime | None = None
    priority: int = 0


class LeaseHistoryResponse(SectionResponse):
    items: tuple[LeaseHistoryItemResponse, ...]
    next_before: tuple[datetime, UUID] | None


class LeaseLogItemResponse(SectionResponse):
    id: int
    lease_id: UUID
    identity_id: UUID
    ts: datetime
    level: int
    level_name: str
    message: str
    fields: dict[str, Any]


class LeaseLogPageResponse(SectionResponse):
    items: tuple[LeaseLogItemResponse, ...]
    next_after: int | None
