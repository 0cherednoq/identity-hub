"""Модели действий над прокси: выбранные, перенос, удаление, проверка, учёт мест группы."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from identity_hub import BatchResult, SpaceHandle
from identity_hub.enums import ProxyStatus
from identity_hub.errors import ValidationFailed
from identity_hub.read.proxies import ProxyFilters
from identity_hub.web._errors import ErrorBody

MAX_PROXY_BULK = 1000
type ProxyAction = Literal[
    "enable",
    "disable",
    "move",
    "delete",
    "set_kind",
    "set_country",
    "set_status",
    "check",
]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _NoParams(_Request):
    pass


class _Disable(_Request):
    reason: str
    unbind: bool = False


class _Move(_Request):
    group: str


class _Delete(_Request):
    unbind: bool = False


class _Kind(_Request):
    kind: str | None


class _Country(_Request):
    country: str | None


class _Status(_Request):
    status: ProxyStatus
    reason: str
    pin_for: timedelta | None = None


_ACTION_PARAMS: dict[ProxyAction, type[_Request]] = {
    "enable": _NoParams,
    "disable": _Disable,
    "move": _Move,
    "delete": _Delete,
    "set_kind": _Kind,
    "set_country": _Country,
    "set_status": _Status,
    "check": _NoParams,
}


class ProxyConditions(_Request):
    """Те же условия, что у `GET /proxies`."""

    group: str | None = None
    status: str | None = None
    kind: str | None = None
    country: str | None = None
    scheme: str | None = None
    capacity: Literal["available", "full", "unbound"] | None = None
    enabled: bool | None = None

    def to_filters(self) -> ProxyFilters:
        return ProxyFilters(
            pool=self.group,
            status=self.status,
            capacity=self.capacity,
            enabled=self.enabled,
            kind=self.kind,
            country=self.country,
            scheme=self.scheme,
        )


class BulkProxyRequest(_Request):
    """`ids` (до 1000) или условия списка `filters`; `action` и его `params`."""

    action: ProxyAction
    params: dict[str, Any] = Field(default_factory=dict)
    ids: Annotated[list[UUID], Field(max_length=MAX_PROXY_BULK)] | None = None
    filters: ProxyConditions | None = None

    def parsed_params(self) -> Any:
        try:
            return _ACTION_PARAMS[self.action].model_validate(self.params)
        except ValidationError as exc:
            raise ValidationFailed(
                "Неверные параметры действия",
                [f"{'.'.join(map(str, issue['loc']))}: {issue['type']}" for issue in exc.errors()],
            ) from None

    async def select_ids(self, handle: SpaceHandle) -> list[UUID]:
        if (self.ids is None) == (self.filters is None):
            raise ValidationFailed("передайте ids или условия выборки filters")
        if self.ids is not None:
            return sorted(set(self.ids))
        assert self.filters is not None
        return await handle.admin.proxy_selection(filters=self.filters.to_filters(), limit=MAX_PROXY_BULK)

    async def apply(self, handle: SpaceHandle, ids: list[UUID], *, actor: str) -> BatchResult[UUID]:
        """Выполнить действие пакетным методом библиотеки (кроме `check`)."""
        params = self.parsed_params()
        proxies = handle.proxies
        if isinstance(params, _Disable):
            return await proxies.set_enabled_many(
                ids, False, reason=params.reason, unbind=params.unbind, actor=actor
            )
        if isinstance(params, _Move):
            return await proxies.move_many(ids, group=params.group, actor=actor)
        if isinstance(params, _Delete):
            return await proxies.delete_many(ids, unbind=params.unbind, actor=actor)
        if isinstance(params, _Kind):
            return await proxies.update_many(ids, kind=params.kind, actor=actor)
        if isinstance(params, _Country):
            return await proxies.update_many(ids, country=params.country, actor=actor)
        if isinstance(params, _Status):
            return await proxies.override_many(
                dict.fromkeys(ids, params.status), reason=params.reason, actor=actor, pin_for=params.pin_for
            )
        return await proxies.set_enabled_many(ids, True, actor=actor)


@dataclass(frozen=True, slots=True)
class ProxyActionResult:
    id: UUID
    ok: bool = True
    error: ErrorBody | None = None


@dataclass(frozen=True, slots=True)
class BulkProxyResponse:
    """Итог по каждому прокси; у `check` — пустой список и `queued`: сколько поставлено в проверку."""

    results: list[ProxyActionResult] = field(default_factory=list)
    queued: int = 0

    @classmethod
    def from_result(cls, result: BatchResult[UUID]) -> BulkProxyResponse:
        rows = [ProxyActionResult(proxy_id) for proxy_id in result.applied]
        rows.extend(
            ProxyActionResult(error.key, False, ErrorBody(error.code, error.message, []))
            for error in result.rejected
        )
        return cls(sorted(rows, key=lambda row: row.id))


class ProxyMoveRequest(_Request):
    group: str


@dataclass(frozen=True, slots=True)
class ProxyDeletedResponse:
    id: UUID
    unbound: int


@dataclass(frozen=True, slots=True)
class ProxyCheckQueuedResponse:
    """Проверка идёт в фоне: результат виден в списке (`checked_at`, `status`)."""

    queued: int


class ProxyPlacesRequest(_Request):
    """Учёт мест группы. `wait` — сколько секунд ждать окончания живых аренд, 0 — ответ сразу."""

    capacity_accounting: Literal["allocations", "bindings"] = "allocations"
    reason: str
    wait: Annotated[float, Field(ge=0, le=60)] = 0
