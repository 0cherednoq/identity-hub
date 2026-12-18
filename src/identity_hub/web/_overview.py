"""Обзор пространства, его пулов и фоновых процессов хаба."""

from datetime import timedelta
from typing import Annotated, Any

from litestar import Request, Router, get, patch, post
from litestar.exceptions import ValidationException
from litestar.params import FromPath, FromQuery, JSONBody, QueryParameter
from pydantic import BaseModel, ConfigDict, Field

from identity_hub import IdentityHub, ProxyPolicy
from identity_hub.service import ProxyDownPolicy
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs, validation_response
from identity_hub.web._overview_models import (
    BackgroundSnapshotResponse,
    OverviewSpaceResponse,
    PoolActivityResponse,
    PoolCapacityResponse,
    SpaceOverviewResponse,
    SpacesMatrixResponse,
)


class CreateSpaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: Annotated[str, Field(min_length=1, max_length=64)]
    title: Annotated[str, Field(max_length=200)] | None = None


class UpdateSpaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    timezone: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    reason: Annotated[str, Field(min_length=1)] | None = None


class PoolProxyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group: Annotated[str, Field(min_length=1)]
    sticky: bool = True
    on_proxy_down: ProxyDownPolicy = ProxyDownPolicy.WAIT

    def to_policy(self) -> ProxyPolicy:
        return ProxyPolicy(group=self.group, sticky=self.sticky, on_proxy_down=self.on_proxy_down)


class PoolCapacityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1)]
    service: str
    tags: list[str] = Field(default_factory=list)
    labels: dict[str, Any] | None = None
    profile: dict[str, Any] | None = None
    proxy_policy: PoolProxyRequest | None = None
    capacity_low: Annotated[int, Field(ge=0)] | None = None
    max_holders: int | None = None


def overview_routes(hub: IdentityHub, auth: Auth) -> Router:
    read_errors = error_specs(401, 403, 404, 422, 500)

    @get("/spaces/{space:str}/overview", responses=read_errors)
    async def space_overview(
        request: Request[Any, Any, Any], space: FromPath[str], service: FromQuery[str | None] = None
    ) -> SpaceOverviewResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        if service is not None:
            await hub.resolve_service(service)
        return SpaceOverviewResponse.model_validate(await handle.admin.overview(service=service))

    @get("/spaces/{space:str}/overview/pools", responses=read_errors)
    async def pool_activity(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        days: Annotated[int, QueryParameter(ge=1, le=366)] = 7,
    ) -> PoolActivityResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        result = await handle.admin.pool_activity(period=timedelta(days=days))
        return PoolActivityResponse.model_validate(result)

    @post("/spaces/{space:str}/overview/pool-capacity", status_code=200, responses=read_errors)
    async def pool_capacity(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[PoolCapacityRequest]
    ) -> PoolCapacityResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        service = await hub.resolve_service(data.service)
        pool = handle.pools.define(
            data.name,
            service=service,
            tags=data.tags,
            labels=data.labels,
            profile=data.profile,
            proxy_policy=data.proxy_policy.to_policy() if data.proxy_policy is not None else None,
            capacity_low=data.capacity_low,
            max_holders=data.max_holders,
        )
        return PoolCapacityResponse.model_validate(await handle.admin.pool_capacity(pool))

    @get("/spaces/matrix", responses=read_errors)
    async def spaces_matrix(
        request: Request[Any, Any, Any], service: FromQuery[str | None] = None
    ) -> SpacesMatrixResponse:
        principal = await require_principal(auth, request, "read")
        if service is not None:
            await hub.resolve_service(service)
        matrix = await hub.spaces_matrix(principal.spaces, service=service, literal_scope=True)
        return SpacesMatrixResponse.model_validate(matrix)

    @post("/spaces/create", responses=error_specs(401, 403, 409, 422, 500))
    async def create_space(
        request: Request[Any, Any, Any], data: JSONBody[CreateSpaceRequest]
    ) -> OverviewSpaceResponse:
        await require_principal(auth, request, "write", space=data.slug)
        handle = await hub.spaces.create(data.slug, data.title)
        return OverviewSpaceResponse.model_validate(await handle.ref())

    @patch("/spaces/{space:str}", responses=error_specs(401, 403, 404, 422, 500))
    async def update_space(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[UpdateSpaceRequest]
    ) -> OverviewSpaceResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.update(
            space, title=data.title, timezone=data.timezone, actor=principal.name, reason=data.reason
        )
        return OverviewSpaceResponse.model_validate(await handle.ref())

    @get("/background", responses=error_specs(401, 403, 500))
    async def background_snapshot(request: Request[Any, Any, Any]) -> BackgroundSnapshotResponse:
        principal = await require_principal(auth, request, "read")
        snapshot = await hub.background_snapshot(principal.spaces, literal_scope=True)
        return BackgroundSnapshotResponse.model_validate(snapshot)

    return Router(
        "/v1",
        route_handlers=[
            space_overview,
            pool_capacity,
            spaces_matrix,
            create_space,
            background_snapshot,
            pool_activity,
            update_space,
        ],
        tags=["overview"],
        exception_handlers={ValidationException: validation_response},
    )
