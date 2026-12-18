"""Сборка HTTP API для проекта, который управляет хабом."""

import os
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from litestar import Litestar, Request, Router, get
from litestar.openapi.config import OpenAPIConfig
from litestar.openapi.plugins import JsonRenderPlugin
from litestar.types import ControllerRouterHandler

from identity_hub import IdentityHub
from identity_hub.geo import GeoDatabase
from identity_hub.web._accounts import accounts_routes
from identity_hub.web._analytics import analytics_routes
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._catalog import catalog_routes
from identity_hub.web._errors import error_response, error_specs, schema_response
from identity_hub.web._events import events_routes
from identity_hub.web._fields import fields_routes
from identity_hub.web._geo import geo_routes
from identity_hub.web._imports import imports_routes
from identity_hub.web._leases import leases_routes
from identity_hub.web._notifications import notifications_routes
from identity_hub.web._overview import overview_routes
from identity_hub.web._proxies import proxies_routes
from identity_hub.web._webhooks import webhooks_routes

_SECTIONS = frozenset(
    {
        "overview",
        "webhooks",
        "notifications",
        "events",
        "leases",
        "catalog",
        "accounts",
        "analytics",
        "imports",
        "geo",
        "proxies",
        "fields",
    }
)


@dataclass(frozen=True, slots=True)
class MeResponse:
    name: str
    permissions: list[str]
    spaces: list[str] | None


def create_identity_api(
    *,
    hub: IdentityHub,
    auth: Auth,
    include: Collection[str] | None = None,
    exclude: Collection[str] | None = None,
    openapi: bool = True,
    max_upload_bytes: int = 100 * 1024 * 1024,
    geo: GeoDatabase | str | os.PathLike[str] | None = None,
) -> Litestar:
    """Создать HTTP API. За запуск и закрытие hub отвечает проект.

    `geo` — каталог базы стран или готовая `GeoDatabase` (нужен `identity-hub[geo]`).
    Без него раздел `geo` отвечает «не настроено», а страна прокси не определяется.
    """
    if include is not None and exclude is not None:
        raise ValueError("Задайте только один из параметров include и exclude")
    specified = frozenset((include if include is not None else exclude) or ())
    if unknown := specified - _SECTIONS:
        raise ValueError(f"Неизвестные разделы HTTP API: {', '.join(sorted(unknown))}")
    sections = specified if include is not None else _SECTIONS - specified
    if max_upload_bytes <= 0:
        raise ValueError("max_upload_bytes должен быть положительным")
    if geo is not None and not isinstance(geo, GeoDatabase):
        geo = GeoDatabase(geo)

    @get("/v1/me", responses=error_specs(401, 403, 500))
    async def me(request: Request[Any, Any, Any]) -> MeResponse:
        principal = await require_principal(auth, request, "read")
        return MeResponse(
            principal.name,
            sorted(principal.permissions),
            sorted(principal.spaces) if principal.spaces is not None else None,
        )

    routes: list[ControllerRouterHandler] = [me]
    if "catalog" in sections:
        routes.append(catalog_routes(hub, auth))
    if "accounts" in sections:
        routes.append(accounts_routes(hub, auth))
    if "imports" in sections:
        routes.append(imports_routes(hub, auth, max_upload_bytes))
    if "leases" in sections:
        routes.append(leases_routes(hub, auth))
    if "events" in sections:
        routes.append(events_routes(hub, auth))
    if "notifications" in sections:
        routes.append(notifications_routes(hub, auth))
    if "webhooks" in sections:
        routes.append(webhooks_routes(hub, auth))
    if "overview" in sections:
        routes.append(overview_routes(hub, auth))
    if "analytics" in sections:
        routes.append(analytics_routes(hub, auth))
    if "geo" in sections:
        routes.append(geo_routes(hub, auth, geo, max_upload_bytes))
    if "proxies" in sections:
        routes.append(proxies_routes(hub, auth))
    if "fields" in sections:
        routes.append(fields_routes(hub, auth))
    return Litestar(
        route_handlers=routes,
        exception_handlers={Exception: error_response},
        logging_config=None,
        openapi_config=OpenAPIConfig(
            title="Identity Hub",
            version="1.0",
            openapi_router=Router(
                "/schema", route_handlers=[], include_in_schema=False, after_request=schema_response
            ),
            render_plugins=[JsonRenderPlugin(path=["/", "/openapi.json"])],
        )
        if openapi
        else None,
    )
