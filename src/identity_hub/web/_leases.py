"""Сводка, история и отзыв аренд."""

from datetime import datetime
from typing import Any
from uuid import UUID

from litestar import Request, Router, get, post
from litestar.exceptions import ValidationException
from litestar.params import FromPath, FromQuery, JSONBody
from pydantic import BaseModel, ConfigDict

from identity_hub import IdentityHub
from identity_hub.errors import NotFound
from identity_hub.read.leases import LeaseFilters, LeaseGroup
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs, validation_response
from identity_hub.web._lease_models import LeaseDashboardResponse, LeaseHistoryResponse, LeaseLogPageResponse
from identity_hub.web._section_models import SectionResponse, before_cursor


class RevokeLeaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str


class RevokeLeaseResponse(SectionResponse):
    revoked: bool


def leases_routes(hub: IdentityHub, auth: Auth) -> Router:
    @get("", responses=error_specs(401, 403, 404, 422, 500))
    async def lease_dashboard(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        pool: FromQuery[str | None] = None,
        service: FromQuery[str | None] = None,
        holder: FromQuery[str | None] = None,
        group_by: FromQuery[LeaseGroup] = "pool",
    ) -> LeaseDashboardResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        result = await handle.admin.lease_dashboard(
            filters=LeaseFilters(pool=pool, service=service, holder=holder), group_by=group_by
        )
        return LeaseDashboardResponse.model_validate(result)

    @get("/history", responses=error_specs(401, 403, 404, 422, 500))
    async def lease_history(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        pool: FromQuery[str | None] = None,
        service: FromQuery[str | None] = None,
        holder: FromQuery[str | None] = None,
        limit: FromQuery[int] = 50,
        before_at: FromQuery[datetime | None] = None,
        before_id: FromQuery[UUID | None] = None,
    ) -> LeaseHistoryResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        result = await handle.admin.lease_history_page(
            filters=LeaseFilters(pool=pool, service=service, holder=holder),
            limit=limit,
            before=before_cursor(before_at, before_id),
        )
        return LeaseHistoryResponse.model_validate(result)

    @get("/{lease_id:uuid}/logs", responses=error_specs(401, 403, 404, 422, 500))
    async def lease_logs(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        lease_id: FromPath[UUID],
        limit: FromQuery[int] = 100,
        after: FromQuery[int | None] = None,
        min_level: FromQuery[int | None] = None,
        since: FromQuery[datetime | None] = None,
        until: FromQuery[datetime | None] = None,
    ) -> LeaseLogPageResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        result = await handle.admin.lease_logs(
            lease_id, limit=limit, after=after, min_level=min_level, since=since, until=until
        )
        return LeaseLogPageResponse.model_validate(result)

    @post("/{lease_id:uuid}/revoke", status_code=200, responses=error_specs(401, 403, 404, 422, 500))
    async def revoke_lease(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        lease_id: FromPath[UUID],
        data: JSONBody[RevokeLeaseRequest],
    ) -> RevokeLeaseResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        revoked = await handle.pools.revoke_lease(lease_id, reason=data.reason, actor=principal.name)
        if not revoked:
            raise NotFound("lease", lease_id)
        return RevokeLeaseResponse(revoked=revoked)

    @post("/accounts/{id:uuid}/revoke", status_code=200, responses=error_specs(401, 403, 404, 422, 500))
    async def revoke_account_leases(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[RevokeLeaseRequest],
    ) -> RevokeLeaseResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        revoked = await handle.pools.revoke(id, reason=data.reason, actor=principal.name)
        return RevokeLeaseResponse(revoked=revoked)

    return Router(
        "/v1/spaces/{space:str}/leases",
        route_handlers=[lease_dashboard, lease_history, revoke_lease, revoke_account_leases, lease_logs],
        tags=["leases"],
        exception_handlers={ValidationException: validation_response},
    )
