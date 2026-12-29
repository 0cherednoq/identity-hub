"""Optional routes. Imported only when the report store is configured."""

import hashlib
from collections.abc import Callable, Coroutine
from typing import Any

from litestar import Request, Response, Router, get
from litestar.exceptions import HTTPException
from litestar.params import FromPath

from identity_hub import IdentityHub, ValidationFailed
from identity_hub.analytics.model import Report, Scope, Window
from identity_hub.analytics.storage import ReportUnavailable, engine, read_report
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs


def hourly_routes(
    hub: IdentityHub, auth: Auth, url: str, window: Window
) -> tuple[Router, Callable[[], Coroutine[Any, Any, None]]]:
    db = engine(url)

    async def close() -> None:
        await db.dispose()

    @get("/{space:str}/analytics/hourly/{service:str}", responses=error_specs(401, 403, 404, 422, 503))
    async def hourly(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        service: FromPath[str],
    ) -> Response[Report]:
        await require_principal(auth, request, "read", space=space)
        if not service or len(service) > 64:
            raise ValidationFailed("Некорректное имя сервиса")
        handle = await hub.spaces.get(space)
        scope = Scope((await handle.ref()).id, service)
        try:
            result = await read_report(db, scope, window)
        except ReportUnavailable as exc:
            raise HTTPException(status_code=503, detail="analytics_unavailable") from exc
        token = hashlib.sha256(repr((scope, result)).encode()).hexdigest()
        return Response(
            content=result, headers={"Cache-Control": "private, no-cache", "ETag": f'W/"{token}"'}
        )

    return Router("/v1/spaces", route_handlers=[hourly], tags=["analytics"]), close
