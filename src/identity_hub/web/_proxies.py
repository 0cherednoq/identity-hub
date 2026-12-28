"""HTTP-раздел прокси: список, карточка, правка, группы, импорт, правила сервиса и замена."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from litestar import Request, Router, delete, get, patch, post
from litestar.exceptions import PermissionDeniedException, ValidationException
from litestar.handlers import HTTPRouteHandler
from litestar.params import FromPath, FromQuery, JSONBody

from identity_hub import IdentityHub, SpaceHandle
from identity_hub.api.proxies import ProxyCheckResult
from identity_hub.proxies import parse_proxy_url
from identity_hub.read.proxies import ProxyFilters
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs, validation_response
from identity_hub.web._proxy_models import (
    ProxyBindingHistoryPageResponse,
    ProxyBoundIdentityResponse,
    ProxyCardResponse,
    ProxyDeleteDownRequest,
    ProxyDeleteDownResponse,
    ProxyDetailResponse,
    ProxyEnabledRequest,
    ProxyGroupCreateRequest,
    ProxyGroupResponse,
    ProxyGroupUpdateRequest,
    ProxyImportRequest,
    ProxyImportResponse,
    ProxyListRequest,
    ProxyPageResponse,
    ProxyReplaceDownRequest,
    ProxyReplacementResponse,
    ProxyRulesResponse,
    ProxyRulesSaveRequest,
    ProxyStatusRequest,
    ProxyUpdateRequest,
)
from identity_hub.web._section_models import before_cursor

type _Capacity = Literal["available", "full", "unbound"]


async def _detail(
    handle: SpaceHandle,
    proxy_id: UUID,
    *,
    history_limit: int = 50,
    history_before: tuple[datetime, UUID] | None = None,
) -> ProxyDetailResponse:
    detail = await handle.admin.proxy_detail(
        proxy_id, history_limit=history_limit, history_before=history_before
    )
    url = await handle.proxies.url(proxy_id)
    address = parse_proxy_url(url)
    return ProxyDetailResponse(
        proxy=ProxyCardResponse.model_validate(detail.proxy),
        url=url,
        username=address.username,
        password=address.password,
        bound_identities=tuple(
            ProxyBoundIdentityResponse.model_validate(row) for row in detail.bound_identities
        ),
        history=ProxyBindingHistoryPageResponse.model_validate(detail.history),
    )


def proxies_routes(hub: IdentityHub, auth: Auth, extra: Sequence[HTTPRouteHandler] = ()) -> Router:
    read_errors = error_specs(401, 403, 404, 422, 500)
    write_errors = error_specs(401, 403, 404, 409, 422, 500)

    @get("/proxies", responses=read_errors)
    async def proxy_page(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        status: FromQuery[str | None] = None,
        kind: FromQuery[str | None] = None,
        country: FromQuery[str | None] = None,
        scheme: FromQuery[str | None] = None,
        group: FromQuery[str | None] = None,
        capacity: FromQuery[_Capacity | None] = None,
        enabled: FromQuery[bool | None] = None,
        limit: FromQuery[int] = 50,
        before_at: FromQuery[datetime | None] = None,
        before_id: FromQuery[UUID | None] = None,
    ) -> ProxyPageResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        page = await handle.admin.proxy_overview(
            filters=ProxyFilters(
                pool=group,
                status=status,
                capacity=capacity,
                enabled=enabled,
                kind=kind,
                country=country,
                scheme=scheme,
            ),
            limit=limit,
            before=before_cursor(before_at, before_id),
        )
        return ProxyPageResponse.model_validate(page)

    @get("/proxies/{id:uuid}", responses=read_errors)
    async def proxy_card(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        history_limit: FromQuery[int] = 50,
        history_before_at: FromQuery[datetime | None] = None,
        history_before_id: FromQuery[UUID | None] = None,
    ) -> ProxyDetailResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        return await _detail(
            handle,
            id,
            history_limit=history_limit,
            history_before=before_cursor(history_before_at, history_before_id),
        )

    @patch("/proxies/{id:uuid}", responses=write_errors)
    async def update_proxy(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[ProxyUpdateRequest],
    ) -> ProxyDetailResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.proxies.update(id, **data.model_dump(exclude_unset=True), actor=principal.name)
        return await _detail(handle, id)

    @post("/proxies/{id:uuid}/enabled", status_code=200, responses=write_errors)
    async def switch_proxy(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[ProxyEnabledRequest],
    ) -> ProxyDetailResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        if data.enabled:
            await handle.proxies.enable(id, actor=principal.name)
        else:
            await handle.proxies.disable(
                id, reason=data.reason or "", actor=principal.name, unbind=data.unbind
            )
        return await _detail(handle, id)

    @post("/proxies/{id:uuid}/status", status_code=200, responses=write_errors)
    async def override_proxy(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[ProxyStatusRequest],
    ) -> ProxyDetailResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.proxies.override(
            id, data.status, reason=data.reason, actor=principal.name, pin_for=data.pin_for
        )
        return await _detail(handle, id)

    @get("/proxies/groups", responses=read_errors)
    async def proxy_groups(request: Request[Any, Any, Any], space: FromPath[str]) -> list[ProxyGroupResponse]:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        return [ProxyGroupResponse.model_validate(group) for group in await handle.proxies.list_groups()]

    @post("/proxies/groups", responses=write_errors)
    async def create_proxy_group(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[ProxyGroupCreateRequest]
    ) -> ProxyGroupResponse:
        await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        group = await handle.proxies.create_group(
            data.name,
            title=data.title,
            access=data.access,
            provider_url=data.provider_url,
            default_kind=data.default_kind,
        )
        return ProxyGroupResponse.model_validate(group)

    @patch("/proxies/groups/{name:str}", responses=write_errors)
    async def update_proxy_group(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        name: FromPath[str],
        data: JSONBody[ProxyGroupUpdateRequest],
    ) -> ProxyGroupResponse:
        await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        group = await handle.proxies.update_group(name, **data.model_dump(exclude_unset=True))
        return ProxyGroupResponse.model_validate(group)

    @delete("/proxies/groups/{name:str}", responses=write_errors)
    async def delete_proxy_group(
        request: Request[Any, Any, Any], space: FromPath[str], name: FromPath[str]
    ) -> None:
        await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.proxies.delete_group(name)

    @post("/proxies/check", status_code=200, responses=read_errors)
    async def check_proxies(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[ProxyListRequest]
    ) -> ProxyCheckResult:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        return await handle.proxies.check(
            data.to_items(), group=data.group, max_identities=data.max_identities
        )

    @post("/proxies/import", status_code=200, responses=write_errors)
    async def import_proxies(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[ProxyImportRequest]
    ) -> ProxyImportResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        result = await handle.proxies.create_many(
            data.to_items(),
            group=data.group,
            max_identities=data.max_identities,
            on_conflict=data.on_conflict,
            on_existing=data.on_existing,
            actor=principal.name,
        )
        return ProxyImportResponse.from_result(result)

    @post("/proxies/delete-down", status_code=200, responses=write_errors)
    async def delete_down_proxies(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[ProxyDeleteDownRequest]
    ) -> ProxyDeleteDownResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        result = await handle.proxies.delete_down(actor=principal.name, group=data.group)
        return ProxyDeleteDownResponse.model_validate(result)

    @get("/services/{service:str}/proxy-rules", responses=read_errors)
    async def proxy_rules(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        service: FromPath[str],
        impact: FromQuery[bool] = False,
    ) -> ProxyRulesResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        return ProxyRulesResponse.model_validate(await handle.proxies.get_rules(service, impact=impact))

    @post("/services/{service:str}/proxy-rules", status_code=200, responses=write_errors)
    async def save_proxy_rules(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        service: FromPath[str],
        data: JSONBody[ProxyRulesSaveRequest],
    ) -> ProxyRulesResponse:
        principal = await require_principal(auth, request, "write", space=space)
        if not data.dry_run and principal.spaces is not None:
            # Сохранённые правила общие для сервиса во всех пространствах (D-378).
            raise PermissionDeniedException()
        handle = await hub.spaces.get(space)
        snapshot = await handle.proxies.save_rules(
            service, data.rules, revision=data.revision, actor=principal.name, dry_run=data.dry_run
        )
        return ProxyRulesResponse.model_validate(snapshot)

    @post("/services/{service:str}/proxies/replace-down", status_code=200, responses=write_errors)
    async def replace_down_proxies(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        service: FromPath[str],
        data: JSONBody[ProxyReplaceDownRequest],
    ) -> ProxyReplacementResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        options = {"reason": data.reason} if data.reason is not None else {}
        result = await handle.proxies.replace_down(
            service, actor=principal.name, dry_run=data.dry_run, **options
        )
        return ProxyReplacementResponse.model_validate(result)

    return Router(
        "/v1/spaces/{space:str}",
        route_handlers=[
            proxy_page,
            proxy_card,
            update_proxy,
            switch_proxy,
            override_proxy,
            proxy_groups,
            create_proxy_group,
            update_proxy_group,
            delete_proxy_group,
            check_proxies,
            import_proxies,
            delete_down_proxies,
            proxy_rules,
            save_proxy_rules,
            replace_down_proxies,
            *extra,
        ],
        tags=["proxies"],
        exception_handlers={ValidationException: validation_response},
    )
