"""HTTP-раздел видов списка аккаунтов: итоговый вид, запись и сброс, общий и личный."""

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from litestar import Request, Router, delete, get, put
from litestar.exceptions import PermissionDeniedException, ValidationException
from litestar.params import FromPath, FromQuery, JSONBody, QueryParameter

from identity_hub import IdentityHub, ViewConfig, ViewPart
from identity_hub.web._auth import Auth, Principal, require_principal
from identity_hub.web._errors import error_specs, validation_response
from identity_hub.web._view_models import ServiceViewResponse, ViewSaveRequest

type _Scope = Literal["personal", "shared"]
# `scope` занято в Litestar под ASGI scope, поэтому параметр запроса читается под другим именем.
_ScopeQuery = Annotated[_Scope, QueryParameter(name="scope")]


def views_routes(hub: IdentityHub, auth: Auth, code: Mapping[str, ViewConfig]) -> Router:
    read_errors = error_specs(401, 403, 404, 409, 500)
    write_errors = error_specs(400, 401, 403, 404, 409, 422, 500)

    async def writer(request: Request[Any, Any, Any], scope: _Scope) -> tuple[Principal, str | None]:
        # Личный вид — настройка самого пользователя; общий вид действует во всех пространствах.
        if scope == "personal":
            principal = await require_principal(auth, request, "read")
            return principal, principal.name
        principal = await require_principal(auth, request, "write")
        if principal.spaces is not None:
            raise PermissionDeniedException()
        return principal, None

    async def response(service: str, principal: Principal) -> ServiceViewResponse:
        view = await hub.views.resolve(service, owner=principal.name, code=code.get(service))
        return ServiceViewResponse.from_view(view)

    @get("/{service:str}/view", responses=read_errors)
    async def service_view(request: Request[Any, Any, Any], service: FromPath[str]) -> ServiceViewResponse:
        principal = await require_principal(auth, request, "read")
        return await response(service, principal)

    @put("/{service:str}/view", responses=write_errors)
    async def save_view(
        request: Request[Any, Any, Any],
        service: FromPath[str],
        data: JSONBody[ViewSaveRequest],
        view_scope: _ScopeQuery = "personal",
    ) -> ServiceViewResponse:
        principal, owner = await writer(request, view_scope)
        await hub.views.save(service, data.parts(), revision=data.revision, actor=principal.name, owner=owner)
        return await response(service, principal)

    @delete("/{service:str}/view", status_code=200, responses=write_errors)
    async def reset_view(
        request: Request[Any, Any, Any],
        service: FromPath[str],
        view_scope: _ScopeQuery = "personal",
        part: FromQuery[ViewPart | None] = None,
        revision: FromQuery[int | None] = None,
    ) -> ServiceViewResponse:
        principal, owner = await writer(request, view_scope)
        await hub.views.reset(service, part, actor=principal.name, owner=owner, revision=revision)
        return await response(service, principal)

    return Router(
        "/v1/services",
        route_handlers=[service_view, save_view, reset_view],
        tags=["views"],
        exception_handlers={ValidationException: validation_response},
    )
