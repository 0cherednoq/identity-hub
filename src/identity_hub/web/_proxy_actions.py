"""HTTP-действия над прокси: выбранные, удаление, перенос, проверка, учёт мест, аккаунты на прокси."""

import asyncio
import logging
from collections.abc import Coroutine
from contextlib import suppress
from datetime import timedelta
from typing import Any
from uuid import UUID

from litestar import Request, Router, delete, get, post
from litestar.exceptions import ValidationException
from litestar.handlers import HTTPRouteHandler
from litestar.params import FromPath, FromQuery, JSONBody

from identity_hub import IdentityHub
from identity_hub.domain.query import parse_query
from identity_hub.errors import NotFound, describe_error
from identity_hub.proxies import ProxyChecker
from identity_hub.read.proxies import ProxyFilters
from identity_hub.read.search import AccountSearchOptions
from identity_hub.web._account_list_models import AccountQueryResponse
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import HttpConflict, error_specs, validation_response
from identity_hub.web._proxies import _detail
from identity_hub.web._proxy_action_models import (
    MAX_PROXY_BULK,
    BulkProxyRequest,
    BulkProxyResponse,
    ProxyCheckQueuedResponse,
    ProxyDeletedResponse,
    ProxyMoveRequest,
    ProxyPlacesRequest,
)
from identity_hub.web._proxy_models import ProxyDetailResponse, ProxyGroupResponse

_logger = logging.getLogger(__name__)


class ProxyCheckRunner:
    """Фоновые проверки прокси функцией проекта: одна проверка группы за раз.

    Задачи живут в процессе приложения. Ошибка задачи пишется в журнал; результат проверки
    библиотека записывает в прокси (`checked_at`, `status`) и события.
    """

    def __init__(self, checker: ProxyChecker | None) -> None:
        self._checker = checker
        self._tasks: set[asyncio.Task[object]] = set()
        self._groups: dict[tuple[str, str], asyncio.Task[object]] = {}

    def checker(self) -> ProxyChecker:
        if self._checker is None:
            raise HttpConflict(
                "proxy_checker_not_configured",
                "Проверка прокси не настроена: передайте proxy_checker в create_identity_api",
            )
        return self._checker

    def start(self, work: Coroutine[Any, Any, object], *, group: tuple[str, str] | None = None) -> None:
        if group is not None:
            running = self._groups.get(group)
            if running is not None and not running.done():
                work.close()
                raise HttpConflict("proxy_check_running", f"Группа {group[1]} уже проверяется")
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        if group is not None:
            self._groups[group] = task
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[object]) -> None:
        self._tasks.discard(task)
        for key, current in list(self._groups.items()):
            if current is task:
                del self._groups[key]
        if not task.cancelled() and (exc := task.exception()) is not None:
            # без traceback: в тексте исключения сетевого клиента бывает URL с паролем прокси
            _logger.warning("фоновая проверка прокси не удалась: %s", describe_error(exc))

    async def stop(self) -> None:
        tasks, self._tasks = list(self._tasks), set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task


def proxy_actions_routes(hub: IdentityHub, auth: Auth, runner: ProxyCheckRunner) -> Router:
    read_errors = error_specs(401, 403, 404, 422, 500)
    write_errors = error_specs(401, 403, 404, 409, 422, 500)

    @post("/proxies/bulk", status_code=200, responses=write_errors)
    async def bulk_proxies(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[BulkProxyRequest]
    ) -> BulkProxyResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        data.parsed_params()
        ids = await data.select_ids(handle)
        if data.action == "check":
            checker = runner.checker()
            runner.start(handle.proxies.recheck_many(ids, checker, actor=principal.name))
            return BulkProxyResponse(queued=len(ids))
        return BulkProxyResponse.from_result(await data.apply(handle, ids, actor=principal.name))

    @post("/proxies/{id:uuid}/move", status_code=200, responses=write_errors)
    async def move_proxy(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[ProxyMoveRequest],
    ) -> ProxyDetailResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.proxies.move(id, group=data.group, actor=principal.name)
        return await _detail(handle, id)

    @get("/proxies/{id:uuid}/accounts", responses=read_errors)
    async def proxy_accounts(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        columns: FromQuery[list[str] | None] = None,
        limit: FromQuery[int] = 50,
        cursor: FromQuery[str | None] = None,
        count: FromQuery[bool] = True,
    ) -> AccountQueryResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        await handle.proxies.get(id)
        page = await handle.admin.account_projection(
            parse_query(""),
            options=AccountSearchOptions(proxy=str(id)),
            columns=columns,
            limit=limit,
            after=cursor,
            count=count,
        )
        return AccountQueryResponse.from_page(page)

    @post("/proxies/groups/{name:str}/check", status_code=202, responses=write_errors)
    async def check_group(
        request: Request[Any, Any, Any], space: FromPath[str], name: FromPath[str]
    ) -> ProxyCheckQueuedResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        checker = runner.checker()
        page = await handle.admin.proxy_overview(filters=ProxyFilters(pool=name), limit=1)
        load = next((row for row in page.pools if row.pool == name), None)
        if load is None and name not in {group.name for group in await handle.proxies.list_groups()}:
            raise NotFound("proxy_group", name)
        queued = min(load.proxies if load is not None else 0, MAX_PROXY_BULK)
        runner.start(
            handle.proxies.recheck_group(
                name, checker, actor=principal.name, limit=MAX_PROXY_BULK, include_alive=True
            ),
            group=(space, name),
        )
        return ProxyCheckQueuedResponse(queued)

    @post("/proxies/groups/{name:str}/places", status_code=200, responses=write_errors)
    async def group_places(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        name: FromPath[str],
        data: JSONBody[ProxyPlacesRequest],
    ) -> ProxyGroupResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        group = await handle.proxies.configure_group(
            name,
            capacity_accounting=data.capacity_accounting,
            actor=principal.name,
            reason=data.reason,
            wait=timedelta(seconds=data.wait),
        )
        return ProxyGroupResponse.model_validate(group)

    return Router(
        "/v1/spaces/{space:str}",
        route_handlers=[bulk_proxies, move_proxy, proxy_accounts, check_group, group_places],
        tags=["proxies"],
        exception_handlers={ValidationException: validation_response},
    )


def proxy_card_actions(hub: IdentityHub, auth: Auth) -> list[HTTPRouteHandler]:
    """Ручки по адресу карточки прокси: регистрируются в роутере `proxies` рядом с GET и PATCH.

    Litestar не объединяет один путь из двух роутеров (ответ OPTIONS у пути один).
    """
    write_errors = error_specs(401, 403, 404, 409, 422, 500)

    @delete("/proxies/{id:uuid}", status_code=200, responses=write_errors)
    async def delete_proxy(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        unbind: FromQuery[bool] = False,
    ) -> ProxyDeletedResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        return ProxyDeletedResponse(id, await handle.proxies.delete(id, actor=principal.name, unbind=unbind))

    return [delete_proxy]
