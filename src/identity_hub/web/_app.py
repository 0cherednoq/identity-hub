"""Сборка HTTP API для проекта, который управляет хабом."""

import os
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from litestar import Litestar, Request, Router, get
from litestar.openapi.config import OpenAPIConfig
from litestar.openapi.plugins import JsonRenderPlugin
from litestar.types import ControllerRouterHandler

from identity_hub import IdentityHub, ValidationFailed, ViewConfig
from identity_hub.geo import GeoDatabase
from identity_hub.proxies import ProxyChecker
from identity_hub.web._accounts import accounts_routes
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._catalog import catalog_routes
from identity_hub.web._errors import error_response, error_specs, schema_response
from identity_hub.web._events import events_routes
from identity_hub.web._fields import fields_routes
from identity_hub.web._geo import GeoFetcher, geo_routes
from identity_hub.web._imports import imports_routes
from identity_hub.web._leases import leases_routes
from identity_hub.web._notifications import notifications_routes
from identity_hub.web._overview import overview_routes
from identity_hub.web._proxies import proxies_routes
from identity_hub.web._proxy_actions import ProxyCheckRunner, proxy_actions_routes, proxy_card_actions
from identity_hub.web._views import views_routes
from identity_hub.web._webhooks import webhooks_routes

_SECTIONS = frozenset(
    {
        "analytics",
        "overview",
        "webhooks",
        "notifications",
        "events",
        "leases",
        "catalog",
        "accounts",
        "imports",
        "geo",
        "proxies",
        "fields",
        "views",
    }
)


@dataclass(frozen=True, slots=True)
class MeResponse:
    name: str
    permissions: list[str]
    spaces: list[str] | None
    analytics: str


def create_identity_api(
    *,
    hub: IdentityHub,
    auth: Auth,
    include: Collection[str] | None = None,
    exclude: Collection[str] | None = None,
    openapi: bool = True,
    analytics: Literal["off", "hourly"] = "off",
    analytics_window: Literal["24h", "7d"] = "24h",
    analytics_url: str | None = None,
    max_upload_bytes: int = 100 * 1024 * 1024,
    geo: GeoDatabase | str | os.PathLike[str] | bool | None = None,
    geo_auto_fetch: bool = True,
    views: Mapping[str, ViewConfig | Mapping[str, Any]] | None = None,
    proxy_checker: ProxyChecker | None = None,
) -> Litestar:
    """Создать HTTP API. За запуск и закрытие hub отвечает проект.

    `geo` — база стран (нужен `identity-hub[geo]`): `True` — каталог по умолчанию
    (`IDENTITY_HUB_GEO_DIR` или кеш пользователя), путь к каталогу или готовая `GeoDatabase`.
    Без него раздел `geo` отвечает «не настроено», а страна прокси не определяется. Если файла
    базы нет, он скачивается в фоне при запуске приложения или первом запросе; `geo_auto_fetch=False`
    это отключает.

    `views` — вид списка аккаунтов, заданный в коде, по имени сервиса: `{"farm": {"columns": [...]}}`.
    Он идёт после личного и общего вида и перед автоматическим (раздел `views`). Форма проверяется
    здесь, поля — при каждом чтении: исчезнувшее поле даёт предупреждение, а не ошибку.

    `proxy_checker` — функция проекта `async (url) -> bool`, которой раздел `proxies` проверяет
    прокси в фоне («проверить выбранные», «проверить группу»). Библиотека в сеть не ходит; без
    функции эти действия отвечают 409 `proxy_checker_not_configured`.
    """
    if include is not None and exclude is not None:
        raise ValueError("Задайте только один из параметров include и exclude")
    specified = frozenset((include if include is not None else exclude) or ())
    if unknown := specified - _SECTIONS:
        raise ValueError(f"Неизвестные разделы HTTP API: {', '.join(sorted(unknown))}")
    sections = specified if include is not None else _SECTIONS - specified
    if analytics not in ("off", "hourly") or analytics_window not in ("24h", "7d"):
        raise ValueError("Expected analytics=off|hourly and analytics_window=24h|7d")
    show_reports = analytics == "hourly" and "analytics" in sections
    if show_reports and not analytics_url:
        raise ValueError("Set analytics_url for hourly reports")
    if max_upload_bytes <= 0:
        raise ValueError("max_upload_bytes должен быть положительным")
    database: GeoDatabase | None
    if geo is None or geo is False:
        database = None
    elif geo is True:
        database = GeoDatabase()
    else:
        database = geo if isinstance(geo, GeoDatabase) else GeoDatabase(geo)
    auto_fetch = geo_auto_fetch and "geo" in sections
    fetcher = GeoFetcher(database) if database is not None and auto_fetch else None
    checks = ProxyCheckRunner(proxy_checker)
    code_views: dict[str, ViewConfig] = {}
    for service, view in (views or {}).items():
        try:
            code_views[service] = ViewConfig.parse(view)
        except ValidationFailed as exc:
            raise ValueError(f"Неверный вид сервиса {service}: {'; '.join(map(str, exc.errors))}") from None

    @get("/v1/me", responses=error_specs(401, 403, 500))
    async def me(request: Request[Any, Any, Any]) -> MeResponse:
        principal = await require_principal(auth, request, "read")
        return MeResponse(
            principal.name,
            sorted(principal.permissions),
            sorted(principal.spaces) if principal.spaces is not None else None,
            "hourly" if show_reports else "off",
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
    if "geo" in sections:
        routes.append(geo_routes(hub, auth, database, max_upload_bytes))
    if "proxies" in sections:
        routes.append(proxies_routes(hub, auth, proxy_card_actions(hub, auth)))
        routes.append(proxy_actions_routes(hub, auth, checks))
    if "fields" in sections:
        routes.append(fields_routes(hub, auth))
    if "views" in sections:
        routes.append(views_routes(hub, auth, code_views))
    shutdown = [checks.stop, *([fetcher.stop] if fetcher is not None else [])]
    if show_reports:
        from identity_hub.web._hourly import hourly_routes

        assert analytics_url is not None
        reports, close_reports = hourly_routes(hub, auth, analytics_url, analytics_window)
        routes.append(reports)
        shutdown.append(close_reports)
    return Litestar(
        route_handlers=routes,
        exception_handlers={Exception: error_response},
        logging_config=None,
        on_startup=[fetcher.start] if fetcher is not None else None,
        on_shutdown=shutdown,
        before_request=fetcher.before_request if fetcher is not None else None,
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
