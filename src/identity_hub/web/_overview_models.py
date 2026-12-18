"""Модели обзора пространств и фоновых процессов."""

from datetime import datetime
from uuid import UUID

from identity_hub.read.background import Health
from identity_hub.web._section_models import SectionResponse


class OverviewSpaceResponse(SectionResponse):
    id: UUID
    slug: str
    title: str
    timezone: str = "UTC"


class FactorCountResponse(SectionResponse):
    factor: str
    states: dict[str, int]


class TierCountResponse(SectionResponse):
    tier: str
    count: int


class RequirementCountResponse(SectionResponse):
    code: str
    count: int
    next_deadline: datetime | None


class ServiceOverviewResponse(SectionResponse):
    service: str
    title: str
    total: int
    eligible: int
    leased: int
    free_eligible: int
    heavy: int
    open_challenges: int
    action_required: int
    added_24h: int
    added_7d: int
    regions: dict[str, dict[str, int]]
    factors: tuple[FactorCountResponse, ...]
    tiers: tuple[TierCountResponse, ...]
    requirements: tuple[RequirementCountResponse, ...]


class SpaceOverviewResponse(SectionResponse):
    space: OverviewSpaceResponse
    total: int
    eligible: int
    leased: int
    free_eligible: int
    heavy: int
    open_challenges: int
    action_required: int
    added_24h: int
    added_7d: int
    services: tuple[ServiceOverviewResponse, ...]


class SpacesMatrixResponse(SectionResponse):
    spaces: tuple[SpaceOverviewResponse, ...]
    service: str | None = None


class PoolActivityItemResponse(SectionResponse):
    pool: str
    service: str
    active: int
    acquired: int
    last_acquired_at: datetime


class PoolActivityResponse(SectionResponse):
    generated_at: datetime
    since: datetime
    pools: tuple[PoolActivityItemResponse, ...]


class PoolCapacityResponse(SectionResponse):
    pool: str
    service: str
    eligible: int
    leased: int
    free: int
    low_threshold: int | None
    state: str


class BackgroundProcessResponse(SectionResponse):
    name: str
    kind: str
    status: Health
    heartbeat_available: bool
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    lag_events: int | None
    lag_seconds: float | None
    backlog: int | None
    failed: int | None
    next_attempt_at: datetime | None
    last_error: str | None
    runbook_hint: str
    stalled: bool = False
    failure_attempts: int = 0


class BackgroundSnapshotResponse(SectionResponse):
    generated_at: datetime
    processes: tuple[BackgroundProcessResponse, ...]
