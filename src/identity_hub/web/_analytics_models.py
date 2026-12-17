"""Модели ответов аналитических отчётов."""

from datetime import datetime
from typing import Literal

from identity_hub.rollups import BucketSize
from identity_hub.web._section_models import SectionResponse


class AnalyticsPointResponse(SectionResponse):
    at: datetime
    value: float


class AnalyticsSeriesGroupResponse(SectionResponse):
    key: str
    points: tuple[AnalyticsPointResponse, ...]
    total: float
    previous_total: float


class AnalyticsSeriesResponse(SectionResponse):
    metric: str
    bucket_size: BucketSize
    group_by: str | None
    groups: tuple[AnalyticsSeriesGroupResponse, ...]
    coverage: Literal["complete", "partial"]
    cache_tag: str


class FunnelStageResponse(SectionResponse):
    key: str
    count: int
    share: float


class FunnelResponse(SectionResponse):
    stages: tuple[FunnelStageResponse, ...]
    cache_tag: str


class TimeToResponse(SectionResponse):
    metric: str
    samples: int
    median_seconds: float | None
    p90_seconds: float | None
    average_attempts: float | None
    cache_tag: str


class CohortCellResponse(SectionResponse):
    offset_days: int
    eligible: int
    good: int
    share: float | None


class CohortRowResponse(SectionResponse):
    cohort_start: datetime
    size: int
    cells: tuple[CohortCellResponse, ...]


class CohortResponse(SectionResponse):
    rows: tuple[CohortRowResponse, ...]
    coverage: Literal["complete", "partial"]
    cache_tag: str


class RateItemResponse(SectionResponse):
    key: str
    added: int
    banned: int
    rate: float


class BanRateResponse(SectionResponse):
    group_by: str
    items: tuple[RateItemResponse, ...]
    cache_tag: str


class HeatmapCellResponse(SectionResponse):
    weekday: int
    hour: int
    leases: int
    operations: int
    failed: int


class UtilizationResponse(SectionResponse):
    leased_seconds: float
    eligible_current: int
    utilization: float | None
    heatmap: tuple[HeatmapCellResponse, ...]
    cache_tag: str


class ProxyQualityResponse(SectionResponse):
    failures: int
    quarantined: int
    dead: int
    recovered: int
    cache_tag: str
