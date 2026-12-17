"""Ручки чтения пространств, сервисов и каталога полей."""

from typing import Any

from litestar import Request, Router, get
from litestar.params import FromPath

from identity_hub import IdentityHub, SpaceHandle
from identity_hub.errors import NotFound
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._catalog_models import CatalogFieldResponse, ServiceResponse, SpaceResponse
from identity_hub.web._errors import error_specs


def catalog_routes(hub: IdentityHub, auth: Auth) -> Router:
    async def readable_space(request: Request[Any, Any, Any], slug: str) -> SpaceHandle:
        await require_principal(auth, request, "read", space=slug)
        return await hub.spaces.get(slug)

    @get("", responses=error_specs(401, 403, 500))
    async def spaces(request: Request[Any, Any, Any]) -> list[SpaceResponse]:
        principal = await require_principal(auth, request, "read")
        listed = await hub.list_spaces(allowed_spaces=principal.spaces)
        # Python API понимает "*" как все пространства. В HTTP разрешения перечисляют точные имена.
        return [
            SpaceResponse.from_info(info)
            for info in listed
            if principal.spaces is None or info.slug in principal.spaces
        ]

    @get("/{space:str}/services", responses=error_specs(400, 401, 403, 404, 409, 500))
    async def services(request: Request[Any, Any, Any], space: FromPath[str]) -> list[ServiceResponse]:
        await readable_space(request, space)
        return [
            ServiceResponse.from_descriptor(item, space)
            for item in await hub.service_catalog(allowed_spaces={space})
        ]

    @get("/{space:str}/services/{service:str}", responses=error_specs(400, 401, 403, 404, 409, 500))
    async def service_detail(
        request: Request[Any, Any, Any], space: FromPath[str], service: FromPath[str]
    ) -> ServiceResponse:
        await readable_space(request, space)
        await hub.resolve_service(service)
        for item in await hub.service_catalog(allowed_spaces={space}):
            if item.name == service:
                return ServiceResponse.from_descriptor(item, space)
        raise NotFound("service", service)

    @get("/{space:str}/services/{service:str}/fields", responses=error_specs(400, 401, 403, 404, 409, 500))
    async def fields(
        request: Request[Any, Any, Any], space: FromPath[str], service: FromPath[str]
    ) -> list[CatalogFieldResponse]:
        handle = await readable_space(request, space)
        catalog = await handle.fields.catalog(service)
        return [CatalogFieldResponse.from_info(field) for field in catalog.values()]

    return Router("/v1/spaces", route_handlers=[spaces, services, service_detail, fields], tags=["catalog"])
