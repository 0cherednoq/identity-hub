"""Временные ряды и аналитические отчёты пространства."""

from datetime import datetime
from typing import Any

from litestar import Request, Router, get, post
from litestar.di import NamedDependency, Provide
from litestar.exceptions import ValidationException
from litestar.params import FromPath, FromQuery, JSONBody
from pydantic import BaseModel, ConfigDict

from identity_hub import IdentityHub
from identity_hub.errors import ValidationFailed
from identity_hub.rollups import BucketSize
from identity_hub.web._analytics_models import (
    AnalyticsSeriesResponse,
    BanRateResponse,
    CohortResponse,
    FunnelResponse,
    ProxyQualityResponse,
    TimeToResponse,
    UtilizationResponse,
)
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs, validation_response


def _query_period(start: FromQuery[datetime], end: FromQuery[datetime]) -> tuple[datetime, datetime]:
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValidationFailed("Укажите часовой пояс в start и end")
    return start, end


class AnalyticsSeriesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: str
    start: datetime
    end: datetime
    bucket_size: BucketSize
    group_by: str | None = None
    dimensions: dict[str, str] | None = None


def analytics_routes(hub: IdentityHub, auth: Auth) -> Router:
    read_errors = error_specs(401, 403, 404, 422, 500)

    @post("/series", status_code=200, responses=read_errors)
    async def analytics_series(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[AnalyticsSeriesRequest]
    ) -> AnalyticsSeriesResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        series = await handle.analytics.series(
            data.metric,
            start=data.start,
            end=data.end,
            bucket_size=data.bucket_size,
            group_by=data.group_by,
            dimensions=data.dimensions,
        )
        return AnalyticsSeriesResponse.model_validate(series)

    @get("/funnel", responses=read_errors)
    async def analytics_funnel(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        period: NamedDependency[tuple[datetime, datetime]],
        service: FromQuery[str | None] = None,
    ) -> FunnelResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        start, end = period
        report = await handle.analytics.funnel(start=start, end=end, service=service)
        return FunnelResponse.model_validate(report)

    @get("/time-to", responses=read_errors)
    async def analytics_time_to(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        period: NamedDependency[tuple[datetime, datetime]],
        metric: FromQuery[str],
        service: FromQuery[str | None] = None,
    ) -> TimeToResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        start, end = period
        report = await handle.analytics.time_to(metric, start=start, end=end, service=service)
        return TimeToResponse.model_validate(report)

    @get("/cohorts", responses=read_errors)
    async def analytics_cohorts(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        period: NamedDependency[tuple[datetime, datetime]],
        offsets: FromQuery[tuple[int, ...]] = (1, 7, 14, 30),
        service: FromQuery[str | None] = None,
    ) -> CohortResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        start, end = period
        report = await handle.analytics.cohorts(start=start, end=end, offsets=offsets, service=service)
        return CohortResponse.model_validate(report)

    @get("/ban-rate", responses=read_errors)
    async def analytics_ban_rate(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        period: NamedDependency[tuple[datetime, datetime]],
        group_by: FromQuery[str],
        service: FromQuery[str | None] = None,
    ) -> BanRateResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        start, end = period
        report = await handle.analytics.ban_rate(start=start, end=end, group_by=group_by, service=service)
        return BanRateResponse.model_validate(report)

    @get("/utilization", responses=read_errors)
    async def analytics_utilization(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        period: NamedDependency[tuple[datetime, datetime]],
        service: FromQuery[str | None] = None,
    ) -> UtilizationResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        start, end = period
        report = await handle.analytics.utilization(start=start, end=end, service=service)
        return UtilizationResponse.model_validate(report)

    @get("/proxy-quality", responses=read_errors)
    async def analytics_proxy_quality(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        period: NamedDependency[tuple[datetime, datetime]],
    ) -> ProxyQualityResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        start, end = period
        report = await handle.analytics.proxy_quality(start=start, end=end)
        return ProxyQualityResponse.model_validate(report)

    return Router(
        "/v1/spaces/{space:str}/analytics",
        route_handlers=[
            analytics_series,
            analytics_funnel,
            analytics_time_to,
            analytics_cohorts,
            analytics_ban_rate,
            analytics_utilization,
            analytics_proxy_quality,
        ],
        tags=["analytics"],
        dependencies={"period": Provide(_query_period, sync_to_thread=False)},
        exception_handlers={ValidationException: validation_response},
    )
