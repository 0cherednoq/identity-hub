"""HTTP раздел полей: итоги по отобранным аккаунтам, история поля, ряды и пересчёт часов."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from litestar import Request, Router, get, post
from litestar.datastructures import ResponseHeader
from litestar.exceptions import ValidationException
from litestar.params import FromPath, FromQuery, JSONBody

from identity_hub import IdentityHub
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs, validation_response
from identity_hub.web._field_models import (
    FieldAggregateRequest,
    FieldAggregateResponse,
    FieldHistoryResponse,
    FieldSeriesResponse,
    RebuildHoursRequest,
    RebuildHoursResponse,
)


def fields_routes(hub: IdentityHub, auth: Auth) -> Router:
    read_errors = error_specs(400, 401, 403, 404, 422, 500)
    no_store = [ResponseHeader(name="Cache-Control", value="no-store")]

    @post(
        "/{space:str}/services/{service:str}/accounts/aggregate",
        status_code=200,
        response_headers=no_store,
        responses=read_errors,
    )
    async def aggregate(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        service: FromPath[str],
        data: JSONBody[FieldAggregateRequest],
    ) -> FieldAggregateResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        query, options = await data.conditions(service).parse(handle)
        result = await handle.fields.aggregate(
            service, measures=data.to_measures(), group_by=data.group_by, query=query, options=options
        )
        return FieldAggregateResponse.model_validate(result)

    @get(
        "/{space:str}/accounts/{id:uuid}/fields/{key:str}/history",
        response_headers=no_store,
        responses=read_errors,
    )
    async def history(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        key: FromPath[str],
        start: FromQuery[datetime | None] = None,
        end: FromQuery[datetime | None] = None,
        limit: FromQuery[int] = 100,
        cursor: FromQuery[str | None] = None,
    ) -> FieldHistoryResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        page = await handle.fields.history(id, key, start=start, end=end, limit=limit, after=cursor)
        return FieldHistoryResponse.model_validate(page)

    @get(
        "/{space:str}/services/{service:str}/fields/{key:str}/series",
        response_headers=no_store,
        responses=read_errors,
    )
    async def series(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        service: FromPath[str],
        key: FromPath[str],
        start: FromQuery[datetime],
        end: FromQuery[datetime],
        mode: FromQuery[Literal["increase", "balance"]] = "increase",
        bucket: FromQuery[Literal["hour", "day"]] = "hour",
    ) -> FieldSeriesResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        points = await handle.fields.series(service, key, mode=mode, start=start, end=end, bucket=bucket)
        return FieldSeriesResponse.model_validate({"points": points}, from_attributes=True)

    @post(
        "/{space:str}/fields/rebuild-hours",
        status_code=200,
        responses=error_specs(400, 401, 403, 404, 422, 500),
    )
    async def rebuild_hours(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[RebuildHoursRequest]
    ) -> RebuildHoursResponse:
        await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        rows = await handle.fields.rebuild_hours(start=data.start, end=data.end, force=data.force)
        return RebuildHoursResponse(rows=rows)

    return Router(
        "/v1/spaces",
        route_handlers=[aggregate, history, series, rebuild_hours],
        tags=["fields"],
        exception_handlers={ValidationException: validation_response},
    )
