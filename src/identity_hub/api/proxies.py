"""`space.proxies` — прокси пространства по группам (IMP-23).

«Группа» (`group`) — сохранённый набор прокси, из которого сервис выдаёт адреса
(`ProxyPolicy.group`). Слово «пул» в API означает только пул аренды (`space.pools`).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from identity_hub._space import require_actor_and_reason
from identity_hub.api._base import Namespace
from identity_hub.api.batch import MAX_BATCH, BatchResult
from identity_hub.api.identities import OnConflict, Page
from identity_hub.enums import ProxyStatus
from identity_hub.errors import (
    AlreadyExists,
    ConcurrentModification,
    NotFound,
    RevisionConflict,
    ValidationFailed,
)
from identity_hub.events import EventDraft
from identity_hub.identities import UNSET, _Unset
from identity_hub.proxies import parse_proxy_url
from identity_hub.proxy_assignment import compose_proxy_policy
from identity_hub.proxy_metadata import normalize_country, validate_kind
from identity_hub.proxy_rules import (
    RULE_BLOCKS,
    ProxyRules,
    ProxyRuleSnapshot,
    SavedProxyRules,
    resolve_rules,
)
from identity_hub.read.search import decode_cursor, encode_cursor
from identity_hub.service import ProxyPolicy, Service
from identity_hub.store.base import NewProxy, ProxyGroupRow, ProxyReadRow, ProxyRow

if TYPE_CHECKING:
    from identity_hub.hub import SpaceHandle
    from identity_hub.pool import Pool
    from identity_hub.proxies import ProxyChecker, ProxyHealthPolicy
    from identity_hub.proxy_replacement import ProxyReplacement
    from identity_hub.store.base import StoreTx

__all__ = [
    "Proxies",
    "Proxy",
    "ProxyCheckItem",
    "ProxyCheckResult",
    "ProxyCreate",
    "ProxyCreateManyResult",
    "ProxyCreated",
    "ProxyDeleteManyResult",
    "ProxyGroup",
    "RecheckReport",
]

MAX_PROXY_PAGE = 200
_DRAIN_POLL_SECONDS = 0.2


async def _require_allocations(tx: StoreTx, groups: Iterable[str]) -> None:
    """Снятие и подтверждение пары по статусу работают только при строгом учёте мест."""
    for name in groups:
        group = await tx.proxy_group(name)
        if group is not None and group.capacity_accounting != "allocations":
            raise ValidationFailed(
                f"действия по статусу аккаунта требуют строгого учёта мест в группе {name}: "
                "дождитесь окончания аренд в пространстве и выполните "
                f"space.proxies.configure_group({name!r}, capacity_accounting='allocations', "
                "actor=..., reason=...)"
            )


class _RolledBack(Exception):
    """Откат транзакции расчёта с готовым результатом."""

    def __init__(self, value: Any) -> None:
        super().__init__("dry run")
        self.value = value


@dataclass(frozen=True, slots=True)
class ProxyGroup:
    name: str
    capacity_accounting: str
    revision: int
    title: str = ""
    access: tuple[str, ...] | None = None
    provider_url: str | None = None
    default_kind: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def _from_row(cls, row: ProxyGroupRow) -> ProxyGroup:
        return cls(
            row.name,
            row.capacity_accounting,
            row.revision,
            row.title,
            row.access,
            row.provider_url,
            row.default_kind,
            row.created_at,
            row.updated_at,
        )


def _group_access(access: Iterable[str] | None) -> tuple[str, ...] | None:
    if access is None:
        return None
    if isinstance(access, str):
        raise ValidationFailed("доступ к группе: нужен список сервисов")
    services = tuple(access)
    if any(
        not isinstance(service, str) or not 1 <= len(service) <= 64 or service.strip() != service
        for service in services
    ):
        raise ValidationFailed("доступ к группе: неверное имя сервиса")
    return tuple(sorted(set(services)))


def _validate_group_metadata(title: str, provider_url: str | None, default_kind: str | None) -> None:
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise ValidationFailed("название группы: от 1 до 200 символов")
    validate_kind(default_kind)
    if provider_url is not None:
        try:
            url = urlsplit(provider_url)
            valid = url.scheme in {"http", "https"} and bool(url.hostname)
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise ValidationFailed("ссылка на поставщика: нужен HTTP(S) URL")


@dataclass(frozen=True, slots=True)
class Proxy:
    """Прокси без логина и пароля. `bound_count` заполняется только в `list()`.

    `status` — наблюдаемое здоровье, `enabled` — намерение оператора. У выключенного
    заполнены `disabled_reason`, `disabled_by`, `disabled_at`. У нового прокси `checked_at=None`.
    """

    id: UUID
    group: str
    scheme: str
    host: str
    port: int
    status: ProxyStatus
    error_score: float
    fail_streak: int
    next_check_at: datetime | None
    pinned_until: datetime | None
    max_identities: int | None
    created_at: datetime
    bound_count: int | None = None
    enabled: bool = True
    disabled_reason: str | None = None
    disabled_by: str | None = None
    disabled_at: datetime | None = None
    reserved_count: int | None = None
    draining_count: int | None = None
    occupied_count: int | None = None
    available_capacity: int | None = None
    capacity_accounting: str | None = None
    cleanup_pending_count: int | None = None
    kind: str | None = None
    country: str | None = None
    country_source: str | None = None
    down_since: datetime | None = None
    resting_until: datetime | None = None
    checked_at: datetime | None = None
    last_check_success_at: datetime | None = None
    last_check_failure_at: datetime | None = None

    @classmethod
    def from_row(cls, row: ProxyRow | ProxyReadRow) -> Proxy:
        return cls(
            id=row.id,
            group=row.pool,
            scheme=row.scheme,
            host=row.host,
            port=row.port,
            status=ProxyStatus(row.status),
            error_score=row.error_score,
            fail_streak=row.fail_streak,
            next_check_at=row.next_check_at,
            pinned_until=row.pinned_until,
            max_identities=row.max_identities,
            created_at=row.created_at,
            bound_count=row.bound_count if isinstance(row, ProxyReadRow) else None,
            enabled=row.enabled,
            disabled_reason=row.disabled_reason,
            disabled_by=row.disabled_by,
            disabled_at=row.disabled_at,
            reserved_count=row.reserved_count if isinstance(row, ProxyReadRow) else None,
            draining_count=row.draining_count if isinstance(row, ProxyReadRow) else None,
            occupied_count=row.occupied_count if isinstance(row, ProxyReadRow) else None,
            available_capacity=max(0, row.max_identities - row.occupied_count)
            if isinstance(row, ProxyReadRow) and row.max_identities is not None
            else None,
            capacity_accounting=row.capacity_accounting if isinstance(row, ProxyReadRow) else None,
            cleanup_pending_count=row.cleanup_pending_count if isinstance(row, ProxyReadRow) else None,
            kind=row.kind,
            country=row.country,
            country_source=row.country_source,
            down_since=row.down_since,
            resting_until=row.resting_until,
            checked_at=row.checked_at,
            last_check_success_at=row.last_check_success_at,
            last_check_failure_at=row.last_check_failure_at,
        )


@dataclass(frozen=True, slots=True)
class RecheckReport:
    """Итог `proxies.recheck_due`: новый статус каждого перепроверенного прокси."""

    statuses: dict[UUID, ProxyStatus]


@dataclass(frozen=True, slots=True)
class ProxyCreate:
    """Прокси для `proxies.create_many`: адрес по частям, необязательные свой `id` и ёмкость.

    По умолчанию ёмкость берётся из `create_many`. Явное `max_identities=None` снимает
    общий предел. Пароль не попадает в `repr`.
    """

    scheme: str
    host: str
    port: int
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    max_identities: int | _Unset | None = UNSET
    id: UUID | None = None
    kind: str | None = None
    country: str | None = None
    country_source: str | None = None

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        id: UUID | None = None,
        max_identities: int | _Unset | None = UNSET,
        kind: str | None = None,
        country: str | None = None,
        country_source: str | None = None,
    ) -> ProxyCreate:
        """Запись из URL `схема://логин:пароль@хост:порт`; ошибка разбора — `ValidationFailed`."""
        parsed = parse_proxy_url(url)
        return cls(
            parsed.scheme,
            parsed.host,
            parsed.port,
            parsed.username,
            parsed.password,
            max_identities,
            id,
            kind,
            country,
            country_source,
        )


@dataclass(frozen=True, slots=True)
class ProxyCreated:
    """Исход одной записи `create_many`: место во входе, id прокси и создан ли он этой записью."""

    index: int
    id: UUID
    created: bool


@dataclass(frozen=True, slots=True)
class ProxyCheckItem:
    """Исход проверки строки. Индексы `index` и `duplicate_of` отсчитываются от нуля.

    `country` и `country_source` — страна строки входа в том виде, в каком её получит запись.
    """

    index: int
    match: Literal["new", "existing", "duplicate", "error"]
    id: UUID | None = None
    group: str | None = None
    duplicate_of: int | None = None
    error: str | None = None
    country: str | None = None
    country_source: str | None = None


@dataclass(frozen=True, slots=True)
class ProxyCheckResult:
    """Итог `proxies.check` в порядке входа."""

    items: list[ProxyCheckItem]


@dataclass(frozen=True, slots=True)
class ProxyCreateManyResult:
    """Итог `proxies.create_many`.

    `items` — исход каждой записи в порядке входа. `created` — новые прокси, `updated` —
    изменённые, `skipped` — id прокси для пропущенных строк.
    """

    created: list[Proxy]
    skipped: list[UUID]
    items: list[ProxyCreated] = field(default_factory=list)
    updated: list[Proxy] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ProxyDeleteManyResult(BatchResult[UUID]):
    """Итог `proxies.delete_many`: удалённые прокси, отказы и общее число отвязанных identity."""

    unbound: int = 0


class Proxies(Namespace):
    """Прокси пространства: `space.proxies`."""

    __slots__ = ()

    async def get_rules(
        self, service: str, *, pool: Pool | None = None, impact: bool = False
    ) -> ProxyRuleSnapshot:
        """Прочитать актуальные правила сервиса и источники блоков для указанного пула.

        `impact=True` добавляет расчёт последствий действующих правил (`ProxyRulesImpact`).
        """
        declared, override = await self._rules_context(service, pool)
        async with self._space._tx(own=True) as tx:
            saved = SavedProxyRules.from_row(await tx.get_service_proxy_policy(service))
        result = self._effective_rules(declared, override, saved)
        return await self._with_impact(service, override, result) if impact else result

    async def save_rules(
        self,
        service: str,
        rules: ProxyRules,
        *,
        revision: int,
        actor: str,
        pool: Pool | None = None,
        dry_run: bool = False,
    ) -> ProxyRuleSnapshot:
        """Сохранить переданные блоки сервиса целиком с проверкой ревизии и приоритета кода.

        `dry_run=True` проходит те же проверки, ничего не сохраняет и возвращает правила, которые
        стали бы действовать, с расчётом последствий (`impact`).
        """
        if type(revision) is not int or revision < 0:
            raise ValidationFailed("revision должна быть целым числом от 0")
        if not isinstance(actor, str) or not actor.strip():
            raise ValidationFailed("для сохранения правил нужен actor")
        if not isinstance(rules, ProxyRules):
            raise ValidationFailed("для сохранения правил нужен объект ProxyRules")
        patch = rules.model_dump(mode="json", exclude_none=True)
        if not patch:
            raise ValidationFailed("нужно передать хотя бы один блок правил прокси")
        declared, override = await self._rules_context(service, pool)
        clock = self._space.hub.clock
        started = clock.monotonic()
        try:
            async with self._space._tx(own=True) as tx:
                current = SavedProxyRules.from_row(await tx.get_service_proxy_policy(service))
                if current.revision != revision:
                    raise ConcurrentModification("service_proxy_policy", service, revision, current.revision)
                effective = self._effective_rules(declared, override, current)
                for block in RULE_BLOCKS:
                    source = effective.sources[block]
                    if block in patch and source in ("service", "pool"):
                        raise ValidationFailed(f"блок правил прокси {block} задан в коде ({source})")
                settings = current.rules.model_dump(mode="json", exclude_none=True) | patch
                row = await tx.put_service_proxy_policy(
                    service, settings, expected_revision=revision, actor=actor
                )
                saved = SavedProxyRules.from_row(row)
                result = self._effective_rules(declared, override, saved)
                if (
                    result.binding is not None
                    and result.rules.assignment is not None
                    and (result.rules.assignment.mode == "unbound")
                ):
                    raise ValidationFailed("режим без привязки несовместим с ProxyBindingPolicy")
                if result.binding is not None and patch.keys() & {"account_status", "groups"}:
                    await _require_allocations(tx, result.rules.groups or ())
                if dry_run:
                    raise _RolledBack(result)
        except _RolledBack as rolled_back:
            return await self._with_impact(service, override, rolled_back.value)
        cache = self._space.hub._proxy_rules_cache
        cached = cache.get(service)
        if cached is None or cached[1].revision <= saved.revision:
            cache[service] = (started, saved)
        return result

    async def _with_impact(
        self, service: str, override: ProxyPolicy | None, snapshot: ProxyRuleSnapshot
    ) -> ProxyRuleSnapshot:
        from identity_hub.proxy_replacement import rules_impact

        pool = await self._rules_pool(service, override, snapshot)
        return replace(snapshot, impact=await rules_impact(self._space, pool))

    async def _rules_pool(
        self, service: str, override: ProxyPolicy | None, snapshot: ProxyRuleSnapshot
    ) -> Pool:
        """Пул-снимок с заданными правилами: тот же выбор прокси, что у выдачи."""
        from identity_hub.pool import Pool

        resolved = await self._space.hub._resolve_service(service, include_disabled=True)
        pool: Pool = Pool(self._space, "identity-hub:proxy-rules", resolved, proxy_policy=override)
        pool._set_proxy_rules(snapshot)
        return pool

    async def replace_down(
        self, service: str, *, actor: str, reason: str = "замена неработающих прокси", dry_run: bool = False
    ) -> ProxyReplacement:
        """Заменить неработающие прокси аккаунтов сервиса сейчас, не дожидаясь срока из правил.

        Рабочие пары не меняются. Аккаунты с включённым неработающим прокси по очереди (раньше
        сломавшиеся первыми) получают свободный подходящий прокси, как при выдаче; мест не
        хватило — остальные остаются на прежних, команду можно повторить. Аккаунт в аренде
        получает новую пару сразу, а аренда дорабатывает на прежнем прокси. Срок в правилах не
        меняется. `dry_run=True` выполняет ту же функцию и откатывает транзакцию: расчёт
        показывает ровно то, что сделала бы команда. Событие `proxy.binding.changed` на каждую пару.
        """
        from identity_hub.proxy_replacement import replace_down

        actor, reason = require_actor_and_reason(actor, reason, "замена неработающих прокси")
        declared, _ = await self._rules_context(service, None)
        try:
            async with self._space._tx(own=True) as tx:
                saved = SavedProxyRules.from_row(await tx.get_service_proxy_policy(service))
                pool = await self._rules_pool(service, None, self._effective_rules(declared, None, saved))
                result = await replace_down(
                    self._space, tx, pool, actor=actor, reason=reason, dry_run=dry_run
                )
                if dry_run:
                    raise _RolledBack(result)
        except _RolledBack as rolled_back:
            planned: ProxyReplacement = rolled_back.value
            return planned
        return result

    async def _rules_context(
        self, service: str, pool: Pool | None
    ) -> tuple[ProxyPolicy | None, ProxyPolicy | None]:
        if pool is not None and (
            pool.service.name != service
            or pool.space.hub is not self._space.hub
            or pool.space.slug != self._space.slug
        ):
            raise ValidationFailed("пул должен принадлежать тому же сервису и пространству")
        resolved = await self._space.hub._resolve_service(service, include_disabled=True)
        return resolved.proxy_policy, pool._declared_proxy_policy() if pool is not None else None

    @staticmethod
    def _effective_rules(
        service_policy: ProxyPolicy | None, pool_policy: ProxyPolicy | None, saved: SavedProxyRules
    ) -> ProxyRuleSnapshot:
        try:
            composed = compose_proxy_policy(service_policy, pool_policy)
        except ValueError as exc:
            raise ValidationFailed(str(exc)) from None
        return resolve_rules(
            service_policy, pool_policy, saved, binding=composed.binding if composed is not None else None
        )

    # ------------------------------------------------------------------ чтение

    async def get_group(self, name: str) -> ProxyGroup:
        from identity_hub.proxy_allocator import validate_group_configuration

        validate_group_configuration(name, "bindings")
        async with self._space._tx() as tx:
            row = await tx.proxy_group(name)
            if row is None:
                raise NotFound("proxy_group", name)
            return ProxyGroup._from_row(row)

    async def list_groups(self) -> list[ProxyGroup]:
        """Вернуть группы пространства по ключу, включая пустые."""
        async with self._space._tx() as tx:
            return [ProxyGroup._from_row(row) for row in await tx.proxy_list_groups()]

    @asynccontextmanager
    async def _group_transaction(self) -> AsyncIterator[StoreTx]:
        if self._space._session is not None or self._space._batch_tx is not None:
            raise ValidationFailed("proxy group configuration requires its own transaction")
        ref = await self._space.ref()
        async with self._space.hub._store.transaction(ref, proxy_configuration=True) as tx:
            yield tx

    async def create_group(
        self,
        name: str,
        *,
        title: str | None = None,
        access: Iterable[str] | None = None,
        provider_url: str | None = None,
        default_kind: str | None = None,
    ) -> ProxyGroup:
        """Создать пустую группу со строгим учётом мест."""
        from identity_hub.proxy_allocator import validate_group_configuration

        validate_group_configuration(name, "allocations")
        title = name if title is None else title
        _validate_group_metadata(title, provider_url, default_kind)
        services = _group_access(access)
        async with self._group_transaction() as tx:
            if await tx.proxy_group(name) is not None:
                raise AlreadyExists("proxy_group", name)
            now = await tx.now()
            row = ProxyGroupRow(
                tx.space.id,
                name,
                "allocations",
                title=title,
                access=services,
                provider_url=provider_url,
                default_kind=default_kind,
                created_at=now,
                updated_at=now,
            )
            await tx.proxy_store_group(row)
            return ProxyGroup._from_row(row)

    async def update_group(
        self,
        name: str,
        *,
        title: str | _Unset = UNSET,
        access: Iterable[str] | _Unset | None = UNSET,
        provider_url: str | _Unset | None = UNSET,
        default_kind: str | _Unset | None = UNSET,
    ) -> ProxyGroup:
        """Изменить метаданные группы с постоянным ключом."""
        from identity_hub.proxy_allocator import validate_group_configuration

        validate_group_configuration(name, "bindings")
        async with self._group_transaction() as tx:
            row = await tx.proxy_group(name)
            if row is None:
                raise NotFound("proxy_group", name)
            updated = replace(
                row,
                title=row.title if isinstance(title, _Unset) else title,
                access=row.access if isinstance(access, _Unset) else _group_access(access),
                provider_url=row.provider_url if isinstance(provider_url, _Unset) else provider_url,
                default_kind=row.default_kind if isinstance(default_kind, _Unset) else default_kind,
            )
            _validate_group_metadata(updated.title, updated.provider_url, updated.default_kind)
            if updated != row:
                updated = replace(updated, updated_at=await tx.now())
                await tx.proxy_store_group(updated)
            return ProxyGroup._from_row(updated)

    async def delete_group(self, name: str) -> None:
        """Удалить пустую группу."""
        from identity_hub.proxy_allocator import validate_group_configuration

        validate_group_configuration(name, "bindings")
        async with self._group_transaction() as tx:
            if await tx.proxy_group(name) is None:
                raise NotFound("proxy_group", name)
            if not await tx.proxy_delete_group(name):
                raise ValidationFailed("группа прокси не пуста")

    async def configure_group(
        self,
        name: str,
        *,
        capacity_accounting: str,
        actor: str,
        reason: str,
        wait: timedelta | None = None,
    ) -> ProxyGroup:
        """Переключить глобальный учёт только после drain, вне транзакции приложения.

        Пока в пространстве есть живые аренды, переключение отклоняется (`ValidationFailed`).
        `wait` — сколько ждать их окончания: повторы идут каждые 0,2 с, новые аренды выдаются
        как обычно, поэтому выдачу на это время стоит остановить. Без `wait` ответ сразу.
        """
        from identity_hub.proxy_allocator import LeasesNotDrained, validate_group_configuration

        actor, reason = require_actor_and_reason(actor, reason, "proxy group configuration")
        validate_group_configuration(name, capacity_accounting)
        if wait is not None and (not isinstance(wait, timedelta) or wait < timedelta(0)):
            raise ValidationFailed("wait: неотрицательный timedelta")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (wait.total_seconds() if wait is not None else 0.0)
        while True:
            try:
                return await self._configure_group(name, capacity_accounting, actor=actor, reason=reason)
            except LeasesNotDrained:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise
                await asyncio.sleep(min(_DRAIN_POLL_SECONDS, remaining))

    async def _configure_group(
        self, name: str, capacity_accounting: str, *, actor: str, reason: str
    ) -> ProxyGroup:
        from identity_hub.proxy_allocator import configure_group

        async with self._group_transaction() as tx:
            previous = await tx.proxy_group(name)
            row, changed = await configure_group(tx, name, capacity_accounting)
            if changed:
                await self._space._emit(
                    tx,
                    EventDraft(
                        "proxy.group.configured",
                        actor=actor,
                        data={
                            "group": name,
                            "capacity_accounting": row.capacity_accounting,
                            "previous": previous.capacity_accounting if previous else "bindings",
                            "revision": row.revision,
                            "reason": reason,
                        },
                    ),
                )
            return ProxyGroup._from_row(row)

    async def get(self, proxy_id: UUID) -> Proxy:
        """Прокси этого пространства или `NotFound`."""
        return Proxy.from_row(await self._space._get_proxy(proxy_id))

    async def list(
        self,
        *,
        group: str | None = None,
        status: ProxyStatus | str | None = None,
        enabled: bool | None = None,
        kind: str | None = None,
        country: str | None = None,
        limit: int = 50,
        after: str | None = None,
    ) -> Page[Proxy]:
        """Страница прокси (от новых к старым) с числом привязанных identity."""
        if not 1 <= limit <= MAX_PROXY_PAGE:
            raise ValidationFailed(f"limit: от 1 до {MAX_PROXY_PAGE}")
        validate_kind(kind)
        country = normalize_country(country)
        before = decode_cursor(after) if after else None
        async with self._space._tx(own=True) as tx:
            rows = await tx.proxy_read_page(
                limit=limit + 1,
                before=before,
                pool=group,
                status=str(status) if status is not None else None,
                capacity=None,
                enabled=enabled,
                kind=kind,
                country=country,
            )
        page = rows[:limit]
        next_cursor = encode_cursor(page[-1].created_at, page[-1].id) if len(rows) > limit else None
        return Page([Proxy.from_row(row) for row in page], next_cursor)

    @property
    def health(self) -> ProxyHealthPolicy:
        """Политика здоровья прокси хаба: пороги ошибок, backoff перепроверки."""
        return self._space._proxy_health

    async def url(self, proxy_id: UUID, *, actor: str | None = None, reason: str | None = None) -> str:
        """URL прокси. Параметры actor и reason сохранены на время перехода."""
        return await self._space._proxy_url(proxy_id)

    async def create(
        self,
        url: str | None = None,
        *,
        group: str,
        scheme: str | None = None,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        max_identities: int | None = 3,
        id: UUID | None = None,
        kind: str | None = None,
        country: str | None = None,
        country_source: str | None = None,
    ) -> Proxy:
        """Добавить прокси в группу; тот же адрес уже есть — `AlreadyExists`."""
        row = self._space._prepare_proxy(
            url,
            group,
            scheme,
            host,
            port,
            username,
            password,
            max_identities,
            id,
            kind=kind,
            country=country,
            country_source=country_source,
        )
        ((created, _is_new),) = await self._space._create_proxies([row], fail_existing=True)
        return Proxy.from_row(created)

    async def ensure(
        self,
        url: str | None = None,
        *,
        group: str,
        scheme: str | None = None,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        max_identities: int | None = 3,
        id: UUID | None = None,
        kind: str | None = None,
        country: str | None = None,
        country_source: str | None = None,
    ) -> tuple[Proxy, bool]:
        """Вернуть существующий прокси с тем же адресом (`False`) или добавить (`True`)."""
        row = self._space._prepare_proxy(
            url,
            group,
            scheme,
            host,
            port,
            username,
            password,
            max_identities,
            id,
            kind=kind,
            country=country,
            country_source=country_source,
        )
        ((found, created),) = await self._space._create_proxies([row])
        return Proxy.from_row(found), created

    async def create_many(
        self,
        items: Iterable[str | ProxyCreate],
        *,
        group: str,
        max_identities: int | None = 3,
        on_conflict: OnConflict | str = OnConflict.FAIL,
        on_existing: Literal["update"] | None = None,
        actor: str = "import",
    ) -> ProxyCreateManyResult:
        """Атомарно добавить прокси одной транзакцией: URL и `ProxyCreate` вперемешку, до 1000.

        `on_conflict` — `OnConflict.FAIL` (существующий адрес или повтор в пачке откатывает всё)
        или `SKIP`. При `on_existing="update"` первая строка с данным отпечатком может обновить
        пароль, тип и страну существующего прокси. Повторы пропускаются. `result.items`
        сопоставляет каждую запись входа с id прокси.
        """
        try:
            on_conflict = OnConflict(on_conflict)
        except ValueError:
            raise ValidationFailed("on_conflict: fail или skip") from None
        if on_existing not in (None, "update"):
            raise ValidationFailed("on_existing: update или None")
        rows = [self._prepare(item, group, max_identities) for item in items]
        if len(rows) > MAX_BATCH:
            raise ValidationFailed(f"пачка: не больше {MAX_BATCH} элементов")
        if on_existing == "update":
            results = await self._space._import_proxies(rows, actor=actor)
        else:
            inserted = await self._space._create_proxies(rows, fail_existing=on_conflict is OnConflict.FAIL)
            results = [(row, "created" if is_new else "skipped") for row, is_new in inserted]
        return ProxyCreateManyResult(
            created=[Proxy.from_row(row) for row, outcome in results if outcome == "created"],
            skipped=[row.id for row, outcome in results if outcome == "skipped"],
            items=[
                ProxyCreated(index, row.id, outcome == "created")
                for index, (row, outcome) in enumerate(results)
            ],
            updated=[Proxy.from_row(row) for row, outcome in results if outcome == "updated"],
        )

    async def check(
        self,
        items: Iterable[str | ProxyCreate],
        *,
        group: str,
        max_identities: int | None = 3,
    ) -> ProxyCheckResult:
        """Проверить до 1000 записей без записи и сетевых проверок."""
        outcomes: list[ProxyCheckItem] = []
        first: dict[str, int] = {}
        for index, item in enumerate(items):
            if index == MAX_BATCH:
                raise ValidationFailed(f"пачка: не больше {MAX_BATCH} элементов")
            try:
                row = self._prepare(item, group, max_identities)
            except ValidationFailed as exc:
                outcomes.append(ProxyCheckItem(index, "error", error=str(exc)))
                continue
            previous = first.setdefault(row.fingerprint, index)
            outcomes.append(
                ProxyCheckItem(
                    index,
                    "new" if previous == index else "duplicate",
                    duplicate_of=None if previous == index else previous,
                    country=row.country,
                    country_source=row.country_source,
                )
            )
        if first:
            matches = await self._space._find_proxy_matches(list(first))
            for fingerprint, (proxy_id, existing_group) in matches.items():
                index = first[fingerprint]
                outcomes[index] = replace(
                    outcomes[index], match="existing", id=proxy_id, group=existing_group
                )
        return ProxyCheckResult(outcomes)

    def _prepare(self, item: str | ProxyCreate, group: str, max_identities: int | None) -> NewProxy:
        if isinstance(item, str):
            return self._space._prepare_proxy(item, group, None, None, None, None, None, max_identities, None)
        if not isinstance(item, ProxyCreate):
            raise ValidationFailed("прокси: нужен URL или ProxyCreate")
        if item.password and not item.username:
            raise ValidationFailed("прокси: пароль без логина не задаётся")
        capacity = max_identities if isinstance(item.max_identities, _Unset) else item.max_identities
        return self._space._prepare_proxy(
            None,
            group,
            item.scheme,
            item.host,
            item.port,
            item.username,
            item.password,
            capacity,
            item.id,
            kind=item.kind,
            country=item.country,
            country_source=item.country_source,
        )

    # ------------------------------------------------------------------ изменение и удаление

    async def replace_credentials(
        self, proxy_id: UUID, *, username: str | None, password: str | None, actor: str
    ) -> Proxy:
        """Сменить логин и пароль прокси; адрес, статус и привязки остаются. Событие `proxy.updated`."""
        return Proxy.from_row(
            await self._space._replace_proxy_credentials(
                proxy_id, username=username, password=password, actor=actor
            )
        )

    async def update(
        self,
        proxy_id: UUID,
        *,
        scheme: str | None = None,
        host: str | None = None,
        port: int | None = None,
        username: str | _Unset | None = UNSET,
        password: str | _Unset | None = UNSET,
        kind: str | _Unset | None = UNSET,
        country: str | _Unset | None = UNSET,
        country_source: str | _Unset | None = UNSET,
        max_identities: int | _Unset | None = UNSET,
        actor: str,
    ) -> Proxy:
        """Сменить адрес прокси (схему, хост, порт); статус, группа и привязки остаются.

        Незаданный параметр не меняется. Логин и пароль можно сменить тем же вызовом; `None`
        убирает значение. Тот же адрес с тем же логином у другого прокси — `AlreadyExists`.
        Событие `proxy.updated` с изменёнными полями и прежним адресом.
        """
        return Proxy.from_row(
            await self._space._update_proxy(
                proxy_id,
                scheme=scheme,
                host=host,
                port=port,
                username=username,
                password=password,
                kind=kind,
                country=country,
                country_source=country_source,
                max_identities=max_identities,
                actor=actor,
            )
        )

    async def move(self, proxy_id: UUID, *, group: str, actor: str) -> Proxy:
        """Перенести прокси в другую группу; привязки сохраняются. Событие `proxy.updated`."""
        return Proxy.from_row(await self._space._move_proxy(proxy_id, group=group, actor=actor))

    async def move_many(
        self, ids: Iterable[UUID], *, group: str, actor: str, atomic: bool = False
    ) -> BatchResult[UUID]:
        """Перенести прокси в группу пачкой, до 1000; события — как у `move`, на каждый прокси.

        Отказ прокси (нет его, перенос между группами с разным учётом мест, занятые места
        строгой группы) не отменяет остальные; `atomic=True` отменяет всё.
        """
        if not isinstance(group, str) or not 1 <= len(group) <= 128:
            raise ValidationFailed("группа прокси: от 1 до 128 символов")

        async def move(handle: SpaceHandle, proxy_id: UUID) -> None:
            await handle._move_proxy(proxy_id, group=group, actor=actor)

        return await self._space._run_batch(ids, move, atomic=atomic)

    async def update_many(
        self,
        ids: Iterable[UUID],
        *,
        kind: str | _Unset | None = UNSET,
        country: str | _Unset | None = UNSET,
        actor: str,
        atomic: bool = False,
    ) -> BatchResult[UUID]:
        """Задать тип или страну прокси пачкой, до 1000; `None` очищает значение.

        Страна получает источник `manual`, как в `update`. Событие `proxy.updated` — на каждый
        изменённый прокси; прокси, у которого значение уже такое, тоже попадает в `applied`.
        """
        if isinstance(kind, _Unset) and isinstance(country, _Unset):
            raise ValidationFailed("прокси: укажите, что изменить")
        validate_kind(None if isinstance(kind, _Unset) else kind)
        if not isinstance(country, _Unset):
            normalize_country(country)

        async def update(handle: SpaceHandle, proxy_id: UUID) -> None:
            await handle._update_proxy(
                proxy_id,
                scheme=None,
                host=None,
                port=None,
                username=UNSET,
                password=UNSET,
                kind=kind,
                country=country,
                country_source=UNSET,
                max_identities=UNSET,
                actor=actor,
            )

        return await self._space._run_batch(ids, update, atomic=atomic)

    async def delete(self, proxy_id: UUID, *, actor: str, unbind: bool = False) -> int:
        """Удалить прокси. С привязанными identity — `ValidationFailed`; `unbind=True` отвязывает их.

        Возвращает число отвязанных identity. События: `proxy.binding.changed` на каждую, `proxy.deleted`.
        """
        return await self._space._delete_proxy(proxy_id, actor=actor, unbind=unbind)

    async def delete_many(
        self, ids: Iterable[UUID], *, actor: str, unbind: bool = False, atomic: bool = False
    ) -> ProxyDeleteManyResult:
        """Удалить прокси одной транзакцией, до 1000. События — как у `delete`, на каждый прокси.

        Прокси с привязанными identity без `unbind=True` попадает в `rejected`
        (`validation_error`), остальные удаляются; `atomic=True` — первый отказ отменяет всё.
        """
        unbound: dict[UUID, int] = {}
        targets = tuple(ids)

        async def prepare(tx: StoreTx) -> None:
            from identity_hub.proxy_allocator import lock_proxy_batch

            await lock_proxy_batch(tx, targets)

        async def delete(handle: SpaceHandle, proxy_id: UUID) -> None:
            unbound[proxy_id] = await handle._delete_proxy(proxy_id, actor=actor, unbind=unbind)

        result = await self._space._run_batch(targets, delete, atomic=atomic, prepare=prepare)
        return ProxyDeleteManyResult(
            result.applied, result.rejected, sum(unbound[proxy_id] for proxy_id in result.applied)
        )

    async def delete_down(self, *, actor: str, group: str | None = None) -> ProxyDeleteManyResult:
        """Удалить неработающие прокси (`quarantined`, `dead`) без аккаунтов, до 1000 за вызов.

        Прокси с парой, резервом или арендой не удаляется. Остальные удаляются как `delete_many`
        без `unbind`: прокси, получивший аккаунт в ходе команды, попадает в `rejected`.
        """
        ids: list[UUID] = []
        for status in (ProxyStatus.QUARANTINED, ProxyStatus.DEAD):
            before: tuple[datetime, UUID] | None = None
            while len(ids) < MAX_BATCH:
                async with self._space._tx(own=True) as tx:
                    rows = await tx.proxy_read_page(
                        limit=MAX_PROXY_PAGE, before=before, pool=group, status=status, capacity=None
                    )
                ids.extend(row.id for row in rows if row.occupied_count == 0 and row.in_lease_count == 0)
                if len(rows) < MAX_PROXY_PAGE:
                    break
                before = (rows[-1].created_at, rows[-1].id)
        return await self.delete_many(ids[:MAX_BATCH], actor=actor)

    # ------------------------------------------------------------------ здоровье и привязка

    async def report_failure(
        self, proxy_id: UUID, *, weight: float = 1.0, actor: str, raw_status: str | None = None
    ) -> ProxyStatus:
        """Сетевая ошибка через прокси; при превышении порога — карантин."""
        return ProxyStatus(
            await self._space._report_proxy_failure(
                proxy_id, weight=weight, actor=actor, raw_status=raw_status
            )
        )

    async def report_success(self, proxy_id: UUID) -> None:
        """Успешный запрос сбрасывает счёт ошибок и возвращает прокси в работу."""
        await self._space._report_proxy_success(proxy_id)

    async def report_many(
        self, outcomes: Mapping[UUID, bool | float], *, actor: str
    ) -> dict[UUID, ProxyStatus]:
        """Результаты своих проверок пачкой, до 1000: `True` — успех, `False` или вес — ошибка.

        Возвращает статус каждого прокси после отчёта; неизвестный прокси в ответ не попадает.
        Как и `report_failure`, это факты внешнего мира: каждый отчёт фиксируется своей
        транзакцией, а не транзакцией `space.using(session)`.
        """
        if len(outcomes) > MAX_BATCH:
            raise ValidationFailed(f"пачка: не больше {MAX_BATCH} элементов")
        statuses: dict[UUID, ProxyStatus] = {}
        for proxy_id, outcome in sorted(outcomes.items(), key=lambda item: item[0]):
            try:
                if outcome is True:
                    await self._space._report_proxy_success(proxy_id, actor=actor)
                    statuses[proxy_id] = (await self.get(proxy_id)).status
                else:
                    weight = 1.0 if outcome is False else float(outcome)
                    statuses[proxy_id] = await self.report_failure(proxy_id, weight=weight, actor=actor)
            except NotFound:
                continue
        return statuses

    async def recheck(self, proxy_id: UUID, checker: ProxyChecker, *, actor: str) -> ProxyStatus:
        """Ручная перепроверка: до двух проверок подряд для выхода из карантина."""
        return ProxyStatus(await self._space._recheck_proxy(proxy_id, checker, actor=actor))

    async def recheck_due(self, checker: ProxyChecker, *, limit: int = 50) -> RecheckReport:
        """Перепроверить прокси, у которых наступил срок: `quarantined` и, раз в `max_backoff`, `dead`.

        Проверки идут параллельно (`ProxyHealthPolicy.check_concurrency`). Закреплённые прокси
        не трогаются. Сбой чекера и одновременный отказ всей группы отказом прокси не считаются.
        """
        results = await self._space._recheck_proxies(checker, limit=limit)
        return RecheckReport({proxy_id: ProxyStatus(status) for proxy_id, status in results.items()})

    async def recheck_group(
        self,
        group: str,
        checker: ProxyChecker,
        *,
        actor: str,
        limit: int = 500,
        include_alive: bool = False,
    ) -> RecheckReport:
        """Перепроверить сейчас все недоступные прокси группы — например, когда провайдер вернулся.

        `include_alive=True` проверяет и рабочие прокси, как `recheck_many` («проверить группу»).
        """
        results = await self._space._recheck_group(
            group, checker, actor=actor, limit=limit, include_alive=include_alive
        )
        return RecheckReport({proxy_id: ProxyStatus(status) for proxy_id, status in results.items()})

    async def recheck_many(self, ids: Iterable[UUID], checker: ProxyChecker, *, actor: str) -> RecheckReport:
        """Проверить выбранные прокси сейчас, до 1000, включая рабочие и выключенные.

        Проверки идут параллельно (`ProxyHealthPolicy.check_concurrency`), вне транзакций.
        Недоступный прокси выходит в `alive` после двух успешных проверок подряд, как в `recheck`.
        У рабочего прокси успех ставит дату проверки `checked_at`, отказ переводит его в
        `quarantined`. Сбой чекера и отказ всех прокси группы разом прокси не меняют, пишется
        `proxy.checker.failed`. Неизвестный прокси пропускается и в отчёт не попадает.
        """
        targets = sorted(set(ids))
        if len(targets) > MAX_BATCH:
            raise ValidationFailed(f"пачка: не больше {MAX_BATCH} элементов")
        results = await self._space._recheck_selected(targets, checker, actor=actor, include_alive=True)
        return RecheckReport({proxy_id: ProxyStatus(status) for proxy_id, status in results.items()})

    async def override(
        self,
        proxy_id: UUID,
        status: ProxyStatus | str,
        *,
        reason: str,
        actor: str,
        pin_for: timedelta | None = None,
    ) -> ProxyStatus:
        """Ручная смена статуса прокси; `pin_for` закрепляет его от автоматических изменений."""
        return ProxyStatus(
            await self._space._override_proxy(proxy_id, status, reason=reason, actor=actor, pin_for=pin_for)
        )

    async def disable(self, proxy_id: UUID, *, reason: str, actor: str, unbind: bool = False) -> Proxy:
        """Выключить прокси: он не выдаётся, автоматика его не трогает; статус здоровья остаётся.

        Привязанные identity не выдаются, пока прокси выключен, и остаются привязанными при любой
        `on_proxy_down`; `unbind=True` отвязывает их в той же транзакции. Событие `proxy.disabled`.
        Повторное выключение ничего не меняет.
        """
        return Proxy.from_row(
            await self._space._set_proxy_enabled(proxy_id, False, actor=actor, reason=reason, unbind=unbind)
        )

    async def enable(self, proxy_id: UUID, *, actor: str) -> Proxy:
        """Включить прокси с прежним статусом здоровья; недоступному назначается перепроверка сейчас.

        Событие `proxy.enabled`. Повторное включение ничего не меняет.
        """
        return Proxy.from_row(await self._space._set_proxy_enabled(proxy_id, True, actor=actor))

    async def set_enabled_many(
        self,
        ids: Iterable[UUID],
        enabled: bool,
        *,
        actor: str,
        reason: str | None = None,
        unbind: bool = False,
        atomic: bool = False,
    ) -> BatchResult[UUID]:
        """Выключить или включить прокси пачкой, до 1000; для выключения причина обязательна.

        `unbind=True` при выключении отвязывает аккаунты, как `disable(..., unbind=True)`.
        """
        if not enabled:
            actor, reason = require_actor_and_reason(actor, reason, "выключение прокси")
        targets = tuple(ids)
        unbinding = unbind and not enabled

        async def prepare(tx: StoreTx) -> None:
            from identity_hub.proxy_allocator import lock_proxy_batch

            await lock_proxy_batch(tx, targets)

        async def switch(handle: SpaceHandle, proxy_id: UUID) -> None:
            await handle._set_proxy_enabled(proxy_id, enabled, actor=actor, reason=reason, unbind=unbinding)

        return await self._space._run_batch(
            targets, switch, atomic=atomic, prepare=prepare if unbinding else None
        )

    async def override_many(
        self,
        statuses: Mapping[UUID, ProxyStatus | str],
        *,
        reason: str,
        actor: str,
        pin_for: timedelta | None = None,
        atomic: bool = False,
    ) -> BatchResult[UUID]:
        """Ручная смена статуса пачкой, до 1000: у каждого прокси свой статус.

        Причина, автор и `pin_for` общие. События — как у `override`, на каждый прокси.
        Неизвестный статус или прокси — отказ своей строки; `atomic=True` отменяет всё.
        """
        actor, reason = require_actor_and_reason(actor, reason, "смена статуса прокси")
        wanted = dict(statuses)

        async def override(handle: SpaceHandle, proxy_id: UUID) -> None:
            try:
                status = ProxyStatus(wanted[proxy_id])
            except ValueError:
                raise ValidationFailed("статус прокси: alive, quarantined или dead") from None
            await handle._override_proxy(proxy_id, status, reason=reason, actor=actor, pin_for=pin_for)

        return await self._space._run_batch(wanted, override, atomic=atomic)

    async def rebind(
        self,
        identity_id: UUID,
        proxy_id: UUID,
        *,
        reason: str,
        actor: str,
        expected_binding_id: UUID | None = None,
    ) -> bool:
        """Доверенное назначение администратора. Ожидаемое поколение защищает от поздней команды."""
        return await self._space._rebind_proxy(
            identity_id, proxy_id, reason=reason, actor=actor, expected_binding_id=expected_binding_id
        )

    async def rebind_many(
        self, bindings: Mapping[UUID, UUID], *, reason: str, actor: str, atomic: bool = False
    ) -> BatchResult[UUID]:
        """Перепривязать пачкой, до 1000: `{identity_id: proxy_id}` одной транзакцией.

        Отказ по identity — нет места (`no_resource_available`), прокси не `alive` или выключен
        (`validation_error`), нет identity или прокси (`not_found`) — не отменяет остальные;
        `atomic=True` отменяет всё. Событие `proxy.binding.changed` — на каждую перенесённую.
        """
        actor, reason = require_actor_and_reason(actor, reason, "перепривязка прокси")
        targets = dict(bindings)

        async def prepare(tx: StoreTx) -> None:
            from identity_hub.proxy_allocator import lock_rebind_batch

            await lock_rebind_batch(tx, targets)

        async def rebind(handle: SpaceHandle, identity_id: UUID) -> None:
            await handle._rebind_proxy(identity_id, targets[identity_id], reason=reason, actor=actor)

        return await self._space._run_batch(targets, rebind, atomic=atomic, prepare=prepare)

    async def unbind(
        self, identity_id: UUID, *, reason: str, actor: str, expected_binding_id: UUID | None = None
    ) -> bool:
        """Снять привязку identity к прокси; `False` — привязки не было.

        В режиме allocations активное использование удерживает место до завершения аренды.
        Следующая аренда выберет прокси по политике сервиса. `expected_binding_id` проверяет поколение.
        Событие `proxy.binding.changed` с `to_proxy_id=None`.
        """
        return await self._space._unbind_identity(
            identity_id, reason=reason, actor=actor, expected_binding_id=expected_binding_id
        )

    async def unbind_many(
        self, ids: Iterable[UUID], *, reason: str, actor: str, atomic: bool = False
    ) -> BatchResult[UUID]:
        """Снять привязку аккаунтов пачкой, до 1000; аккаунт без привязки тоже в `applied`.

        Отказ по аккаунту (`not_found`) не отменяет остальные; `atomic=True` отменяет всё.
        Событие `proxy.binding.changed` с `to_proxy_id=None` — на каждую снятую пару.
        """
        actor, reason = require_actor_and_reason(actor, reason, "отвязка прокси")
        targets = tuple(ids)

        async def prepare(tx: StoreTx) -> None:
            from identity_hub.proxy_allocator import lock_identity_proxy_rows

            await lock_identity_proxy_rows(tx, targets)

        async def unbind(handle: SpaceHandle, identity_id: UUID) -> None:
            await handle._unbind_identity(identity_id, reason=reason, actor=actor)

        return await self._space._run_batch(targets, unbind, atomic=atomic, prepare=prepare)

    async def assign(self, identity_id: UUID, *, reason: str, actor: str) -> UUID:
        """Назначить аккаунту прокси по правилам его сервиса сейчас; вернуть id прокси.

        Выбор тот же, что при выдаче: группы и доступ, фильтры, пределы, отдых, наименее
        занятый включённый `alive`. Текущая пара считается занятой: при пределе аккаунтов сервиса
        на прокси аккаунт уходит на другой свободный, без предела может остаться на текущем,
        если тот наименее занят (тогда пара не меняется и события нет). Нет места —
        `LeaseUnavailable`; сервис без закреплённых прокси или без групп — `ValidationFailed`.
        Аккаунт в аренде получает новую пару сразу, аренда дорабатывает на прежнем прокси.
        Событие `proxy.binding.changed`.
        """
        assigned: dict[UUID, UUID] = {}
        await self._assign([identity_id], reason=reason, actor=actor, atomic=True, assigned=assigned)
        return assigned[identity_id]

    async def assign_many(
        self, ids: Iterable[UUID], *, reason: str, actor: str, atomic: bool = False
    ) -> BatchResult[UUID]:
        """`assign` пачкой, до 1000, одной транзакцией; аккаунты могут быть разных сервисов.

        Отказ по аккаунту — нет места (`no_resource_available`), правила не дают прокси
        (`validation_error`), нет аккаунта (`not_found`) — не отменяет остальные.
        """
        return await self._assign(ids, reason=reason, actor=actor, atomic=atomic, assigned={})

    async def _assign(
        self,
        ids: Iterable[UUID],
        *,
        reason: str,
        actor: str,
        atomic: bool,
        assigned: dict[UUID, UUID],
    ) -> BatchResult[UUID]:
        from identity_hub.proxy_allocator import lock_identity_proxy_rows
        from identity_hub.proxy_replacement import assign_by_rules, target_groups

        actor, reason = require_actor_and_reason(actor, reason, "назначение прокси")
        targets = tuple(ids)
        async with self._space._tx(own=True) as tx:
            services = {
                row.id: row.service for row in [await tx.get_identity(key) for key in set(targets)] if row
            }
            saved = {
                name: SavedProxyRules.from_row(await tx.get_service_proxy_policy(name))
                for name in set(services.values())
            }
        pools: dict[str, Pool] = {}
        for name, rules in saved.items():
            declared, _ = await self._rules_context(name, None)
            pools[name] = await self._rules_pool(name, None, self._effective_rules(declared, None, rules))
        groups: dict[str, list[str]] = {}

        async def prepare(tx: StoreTx) -> None:
            proxies: list[UUID] = []
            for name, pool in pools.items():
                groups[name] = await target_groups(tx, pool)
                for group in groups[name]:
                    proxies.extend(row.id for row in await tx.proxy_group_proxies(group))
            await lock_identity_proxy_rows(tx, targets, additional_proxy_ids=proxies)

        async def assign(handle: SpaceHandle, identity_id: UUID) -> None:
            service = services.get(identity_id)
            if service is None:
                raise NotFound("identity", identity_id)
            async with handle._tx() as tx:
                assigned[identity_id] = await assign_by_rules(
                    handle,
                    tx,
                    pools[service],
                    identity_id,
                    groups=groups[service],
                    actor=actor,
                    reason=reason,
                )

        return await self._space._run_batch(targets, assign, atomic=atomic, prepare=prepare)

    async def reconcile_bindings(
        self,
        ids: Iterable[UUID],
        *,
        service: Service | str,
        actor: str,
        reason: str,
        proxy_policy: ProxyPolicy | None = None,
        expected_service_revision: int | None = None,
        expected_bindings: Mapping[UUID, UUID] | None = None,
        atomic: bool = False,
    ) -> BatchResult[UUID]:
        """Применить текущие правила к существующим назначениям; без подтверждения резерва.

        Override задаётся явно и компонуется с текущим Service. Снятие удерживает live use
        в draining. Изменение политики делает доказательство старой проверки устаревшим.
        expected_bindings защищает от позднего задания над прежним поколением пары.
        """
        from identity_hub.pool import Pool
        from identity_hub.proxy_allocator import lock_identity_proxy_rows
        from identity_hub.proxy_reconciliation import reconcile

        actor, reason = require_actor_and_reason(actor, reason, "согласование политики прокси")
        if expected_service_revision is not None and (
            isinstance(expected_service_revision, bool)
            or not isinstance(expected_service_revision, int)
            or expected_service_revision < 1
        ):
            raise ValidationFailed("expected_service_revision requires a positive integer")
        resolved = await self._space.hub.resolve_service(
            service.name if isinstance(service, Service) else service
        )
        root: Pool = Pool(
            self._space, "identity-hub:proxy-reconcile", resolved, proxy_policy=proxy_policy, holder=actor
        )
        pool = await root._for_service(resolved)
        if expected_service_revision is not None and pool._service_revision != expected_service_revision:
            raise RevisionConflict(
                "service", resolved.name, expected_service_revision, pool._service_revision
            )
        targets = tuple(ids)
        expected = dict(expected_bindings or {})
        if expected_bindings is not None and set(expected) != set(targets):
            raise ValidationFailed("expected_bindings must cover exactly the selected identities")

        async def prepare(tx: StoreTx) -> None:
            await lock_identity_proxy_rows(tx, targets)

        async def apply(handle: SpaceHandle, identity_id: UUID) -> None:
            async with handle._tx() as tx:
                await reconcile(
                    handle,
                    tx,
                    identity_id,
                    pool,
                    actor=actor,
                    reason=reason,
                    expected_binding_id=expected.get(identity_id),
                )

        return await self._space._run_batch(targets, apply, atomic=atomic, prepare=prepare)
