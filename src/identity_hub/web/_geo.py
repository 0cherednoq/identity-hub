"""HTTP-раздел базы стран: сведения, скачивание, загрузка, страна прокси."""

import asyncio
from contextlib import suppress
from typing import Any

from litestar import MediaType, Request, Response, Router, get, post
from litestar.exceptions import PermissionDeniedException, ValidationException
from litestar.params import FromPath, JSONBody, MultipartBody

from identity_hub import IdentityHub
from identity_hub.api.proxies import ProxyCheckResult
from identity_hub.errors import Blocker, OperationNotAllowed
from identity_hub.geo import (
    CountryAssignment,
    GeoDatabase,
    GeoDownloadFailed,
    assign_countries,
    with_countries,
)
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import ErrorBody, ErrorResponse, error_specs, validation_response
from identity_hub.web._geo_models import GeoInfoResponse, GeoUpload
from identity_hub.web._proxy_models import ProxyImportResponse, ProxyListRequest

_ATTRIBUTION = (
    "Страна определяется по базе DB-IP Lite (https://db-ip.com), лицензия CC BY 4.0 "
    "(https://creativecommons.org/licenses/by/4.0/). Адреса прокси никуда не отправляются."
)
_POST_ERRORS = (400, 401, 403, 404, 409, 413, 422, 500)


def _download_failed(_request: Request[Any, Any, Any], exc: GeoDownloadFailed) -> Response[ErrorResponse]:
    return Response(
        ErrorResponse(ErrorBody("geo_download_failed", str(exc), [])),
        status_code=502,
        media_type=MediaType.JSON,
    )


class GeoFetcher:
    """Фоновое скачивание базы стран, если файла нет: при запуске приложения и при запросе.

    Внутри FastAPI жизненный цикл подключённого приложения не запускается, поэтому скачивание
    начинает и первый запрос. Старт и запрос не ждут скачивания; повторы реже часа отсекает
    `GeoDatabase.ensure`.
    """

    def __init__(self, geo: GeoDatabase) -> None:
        self._geo = geo
        self._task: asyncio.Task[object] | None = None

    def start(self) -> None:
        if (self._task is not None and not self._task.done()) or self._geo.path.exists():
            return
        self._task = asyncio.get_running_loop().create_task(self._geo.ensure())

    async def before_request(self, _request: Request[Any, Any, Any]) -> None:
        self.start()

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def geo_routes(hub: IdentityHub, auth: Auth, geo: GeoDatabase | None, max_upload_bytes: int) -> Router:
    async def require_owner(request: Request[Any, Any, Any]) -> GeoDatabase:
        """Замена базы касается всех пространств: нужна запись без ограничения пространств."""
        principal = await require_principal(auth, request, "write")
        if principal.spaces is not None:
            raise PermissionDeniedException()
        if geo is None:
            raise OperationNotAllowed("geo", [Blocker("geo_not_configured", "каталог базы стран не задан")])
        return geo

    @get("/geo", description=_ATTRIBUTION, responses=error_specs(401, 403, 500))
    async def info(request: Request[Any, Any, Any]) -> GeoInfoResponse:
        await require_principal(auth, request, "read")
        return GeoInfoResponse.from_info(geo.info() if geo is not None else None)

    @post(
        "/geo/download",
        status_code=200,
        description=_ATTRIBUTION,
        responses=error_specs(401, 403, 409, 500, 502),
    )
    async def download(request: Request[Any, Any, Any]) -> GeoInfoResponse:
        database = await require_owner(request)
        await request.body()
        return GeoInfoResponse.from_info(await database.download())

    @post("/geo/upload", status_code=200, description=_ATTRIBUTION, responses=error_specs(*_POST_ERRORS))
    async def upload(request: Request[Any, Any, Any], data: MultipartBody[GeoUpload]) -> GeoInfoResponse:
        database = await require_owner(request)
        return GeoInfoResponse.from_info(await database.install(await data.file.read()))

    @post(
        "/spaces/{space:str}/geo/assign",
        status_code=200,
        description=_ATTRIBUTION,
        responses=error_specs(*_POST_ERRORS),
    )
    async def assign(request: Request[Any, Any, Any], space: FromPath[str]) -> CountryAssignment:
        principal = await require_principal(auth, request, "write", space=space)
        await request.body()
        handle = await hub.spaces.get(space)
        if geo is None:
            raise OperationNotAllowed("geo", [Blocker("geo_not_configured", "каталог базы стран не задан")])
        return await assign_countries(handle, geo, actor=principal.name)

    @post(
        "/spaces/{space:str}/geo/proxies/check",
        status_code=200,
        description=_ATTRIBUTION,
        responses=error_specs(*_POST_ERRORS),
    )
    async def check(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[ProxyListRequest]
    ) -> ProxyCheckResult:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        return await handle.proxies.check(
            with_countries(data.to_items(), geo), group=data.group, max_identities=data.max_identities
        )

    @post(
        "/spaces/{space:str}/geo/proxies/import",
        status_code=200,
        description=_ATTRIBUTION,
        responses=error_specs(*_POST_ERRORS),
    )
    async def import_proxies(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[ProxyListRequest]
    ) -> ProxyImportResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        result = await handle.proxies.create_many(
            with_countries(data.to_items(), geo),
            group=data.group,
            max_identities=data.max_identities,
            on_existing="update",
            actor=principal.name,
        )
        return ProxyImportResponse.from_result(result)

    return Router(
        "/v1",
        route_handlers=[info, download, upload, assign, check, import_proxies],
        tags=["geo"],
        exception_handlers={ValidationException: validation_response, GeoDownloadFailed: _download_failed},
        request_max_body_size=max_upload_bytes,
    )
