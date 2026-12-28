"""Пул: выборка аккаунтов сервиса в пространстве + политики аренды (ТЗ §2, FR-6.1, G-1.2)."""

from __future__ import annotations

import os
import re
import socket
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Generic
from uuid import UUID

from identity_hub.domain.admissibility import compile_rule
from identity_hub.domain.data import normalize_tag, validate_labels
from identity_hub.domain.profile_query import TYPED_EQUALITY_KINDS, expand_profile_filter, profile_equality
from identity_hub.domain.redaction import sanitize_text
from identity_hub.enums import Lifecycle, Standing
from identity_hub.errors import ValidationFailed
from identity_hub.events import EventDraft
from identity_hub.metrics import record_metric
from identity_hub.protocols import TCreds, TSession
from identity_hub.proxy_rules import ProxyRuleSnapshot, SavedProxyRules, load_saved_rules, resolve_rules
from identity_hub.service import Pacing, ProxyDownPolicy, ProxyPolicy, Service
from identity_hub.store.base import CandidateQuery, IdentityRow, LeaseOptions, QuotaCharge, StoreTx

if TYPE_CHECKING:
    from sqlalchemy import Select

    from identity_hub.api.identities import Identity


if TYPE_CHECKING:
    from identity_hub._space import SpaceBase
    from identity_hub.lease import Lease, OnLost

__all__ = [
    "DEFAULT_STANDING",
    "EligibleCapacity",
    "LeaseTiming",
    "Pool",
    "PoolCapacity",
    "PoolsMixin",
    "default_holder",
]

DEFAULT_STANDING = frozenset({Standing.GOOD, Standing.LIMITED})


def default_holder() -> str:
    """hostname:pid — кто держит аренду (для админки)."""
    return f"{socket.gethostname()}:{os.getpid()}"


@dataclass(frozen=True)
class LeaseTiming:
    """TTL, heartbeat и запас самоограждения (ТЗ FR-6.2, 6.3, G-1.2, G-1.3)."""

    ttl: timedelta = timedelta(seconds=60)
    heartbeat: timedelta = timedelta(seconds=20)
    safety_margin: timedelta = timedelta(seconds=20)
    # как часто heartbeat пишет в историю время и счётчики операций; между — только ih_leases (D-210)
    stats_flush: timedelta = timedelta(minutes=5)

    def __post_init__(self) -> None:
        if self.heartbeat * 3 > self.ttl:
            raise ValidationFailed("heartbeat должен быть ≤ TTL/3 (G-1.2)")
        if self.stats_flush < self.heartbeat:
            raise ValidationFailed("stats_flush должен быть ≥ heartbeat")
        if self.safety_margin < self.heartbeat:
            raise ValidationFailed("safety_margin должен быть ≥ heartbeat (G-1.2)")
        if self.safety_margin >= self.ttl:
            raise ValidationFailed("safety_margin должен быть меньше TTL")


PURPOSE_PATTERN = re.compile(r"[a-z0-9_.:-]{1,64}")
REF_LIMIT = 256


def check_purpose(value: str) -> str:
    """Метка вида работы: по ней группируют, поэтому набор символов узкий."""
    if not isinstance(value, str) or PURPOSE_PATTERN.fullmatch(value) is None:
        raise ValidationFailed("purpose: от 1 до 64 символов из a-z, 0-9 и _ . : -")
    return value


def check_ref(value: str) -> str:
    """Ссылка на задачу: свободный текст до 256 символов, без встроенных секретов."""
    if not isinstance(value, str) or not value or len(value) > REF_LIMIT:
        raise ValidationFailed(f"ref: от 1 до {REF_LIMIT} символов")
    return sanitize_text(value, limit=REF_LIMIT) or value


def check_max_hold(value: timedelta, timing: LeaseTiming) -> timedelta:
    """Потолок удержания: держатель теряет аренду за `safety_margin` до него, поэтому он длиннее запаса."""
    if not isinstance(value, timedelta) or value <= timing.safety_margin:
        raise ValidationFailed("max_hold должен быть больше safety_margin")
    return value


def check_reserve(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 1000:
        raise ValidationFailed("reserve/keep_free: целое число от 0 до 1000")
    return value


def check_priority(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not -(2**31) <= value < 2**31:
        raise ValidationFailed("priority: знаковое 32-битное целое")
    return value


@dataclass(frozen=True, slots=True)
class PoolCapacity:
    """Свободная ёмкость пула до и после применения резерва."""

    free: int
    reserved: int
    available: int


@dataclass(frozen=True, slots=True)
class EligibleCapacity:
    """Полная пригодная ёмкость пула, включая аккаунты под живой арендой."""

    eligible: int
    free: int
    leased: int
    reserved: int
    allocatable: int


@dataclass
class Pool(Generic[TCreds, TSession]):  # noqa: UP046 - defaults preserve unparameterized API
    """Выборка аккаунтов сервиса по тегам и политикам для конкретного применения."""

    space: SpaceBase
    name: str
    service: Service[TCreds, TSession]
    tags: frozenset[str] = frozenset()
    labels: dict[str, Any] = field(default_factory=dict)
    profile: dict[str, Any] = field(default_factory=dict)
    pacing: Pacing | None = None
    proxy_policy: ProxyPolicy | None = None
    timing: LeaseTiming = field(default_factory=LeaseTiming)
    holder: str = field(default_factory=default_holder)
    capacity_low: int | None = None  # порог события pool.capacity.low (P8.2)
    purpose: str | None = None  # назначение аренд пула по умолчанию (N1.1)
    max_hold: timedelta | None = None  # потолок удержания аренд пула по умолчанию (N1.2)
    reserve: int = 0
    reserve_strict: bool = False
    priority: int = 0
    yield_grace: timedelta | None = None
    # Сколько живых аренд ЭТОГО пула допускает один аккаунт (D-358); None — только лимит сервиса.
    # Аренды других пулов не считаются: «одна проверка на аккаунт» не мешает парсингу.
    max_holders: int | None = None
    _capacity_state: str = field(default="ok", init=False, repr=False)
    _proxy_override: ProxyPolicy | None = field(default=None, init=False, repr=False)
    _proxy_composed: ProxyPolicy | None = field(default=None, init=False, repr=False)
    _proxy_rules: ProxyRuleSnapshot = field(init=False, repr=False)
    _capacity_owner: Pool[TCreds, TSession] | None = field(
        default=None, init=False, repr=False, compare=False
    )
    _service_revision: int | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.name or len(self.name) > 128:
            raise ValidationFailed("имя пула: от 1 до 128 символов")
        self.labels = dict(validate_labels(self.labels))
        if self.purpose is not None:
            self.purpose = check_purpose(self.purpose)
        if self.max_hold is not None:
            check_max_hold(self.max_hold, self.timing)
        self.reserve = check_reserve(self.reserve)
        self.priority = check_priority(self.priority)
        limit = self.max_holders
        if limit is not None:
            if type(limit) is not int or limit < 1:
                raise ValidationFailed("max_holders пула: целое число от 1 или None")
            service_limit = self.service.max_holders
            if service_limit is not None and limit > service_limit:
                raise ValidationFailed("max_holders пула не может превышать лимит сервиса")
        if self.yield_grace is not None and (
            not isinstance(self.yield_grace, timedelta) or self.yield_grace <= timedelta(0)
        ):
            raise ValidationFailed("yield_grace должен быть положительным timedelta")
        # резерв, приоритет и уступка — конкуренция за единственное место на аккаунте (D-354)
        if self.reserve and not self.exclusive:
            raise ValidationFailed(
                "reserve поддерживается только при лимите сервиса в одного держателя (max_holders=1)"
            )
        if self.priority and not self.exclusive:
            raise ValidationFailed(
                "priority поддерживается только при лимите сервиса в одного держателя (max_holders=1)"
            )
        if self.yield_grace is not None and not self.exclusive:
            raise ValidationFailed(
                "yield_grace поддерживается только при лимите сервиса в одного держателя (max_holders=1)"
            )
        _check_profile_filter(self.service, self.profile)
        from identity_hub.proxy_assignment import compose_proxy_policy

        self._proxy_override = self.proxy_policy
        try:
            composed = compose_proxy_policy(self.service.proxy_policy, self.proxy_policy)
        except ValueError as exc:
            raise ValidationFailed(str(exc)) from None
        self.service.validate_proxy_policy(composed)
        self._set_proxy_rules(
            resolve_rules(
                self.service.proxy_policy,
                self._proxy_override,
                SavedProxyRules(),
                binding=composed.binding if composed is not None else None,
            )
        )

    def _set_proxy_rules(self, snapshot: ProxyRuleSnapshot) -> None:
        self._proxy_rules = snapshot
        self.proxy_policy = None
        if snapshot.rules.groups:
            assignment = snapshot.rules.assignment
            assert assignment is not None
            if assignment.mode == "unbound" and snapshot.binding is not None:
                raise ValidationFailed("режим без привязки несовместим с ProxyBindingPolicy")
            self.proxy_policy = ProxyPolicy(
                group=snapshot.rules.groups[0],
                sticky=assignment.mode != "unbound",
                max_identities=snapshot.max_identities,
                on_proxy_down=snapshot.on_proxy_down,
                binding=snapshot.binding,
            )
        self._proxy_composed = self.proxy_policy

    def _declared_proxy_policy(self) -> ProxyPolicy | None:
        return self._proxy_override if self.proxy_policy is self._proxy_composed else self.proxy_policy

    async def _for_service(
        self, service: Service[TCreds, TSession], *, tx: StoreTx | None = None
    ) -> Pool[TCreds, TSession]:
        """Снимок выдачи: параллельный acquire не меняет Service/policy уже выданной аренды."""
        override = self._declared_proxy_policy()
        snapshot = replace(self, service=service, proxy_policy=override)
        saved = await load_saved_rules(self.space, service.name, tx=tx)
        if saved.revision:
            snapshot._set_proxy_rules(
                resolve_rules(service.proxy_policy, override, saved, binding=snapshot._proxy_rules.binding)
            )
        snapshot._capacity_owner = self._capacity_owner or self
        snapshot._service_revision = self.space.hub._runtime_service_revisions.get(service.name)
        if self._capacity_owner is None:
            self.service, self.proxy_policy = service, snapshot.proxy_policy
            self._proxy_override, self._proxy_composed = override, snapshot.proxy_policy
            self._proxy_rules = snapshot._proxy_rules
        return snapshot

    @property
    def exclusive(self) -> bool:
        """Лимит сервиса — один держатель на аккаунт (D-354)."""
        return self.service.max_holders == 1

    def candidate_query(
        self,
        *,
        for_operation: str | None = None,
        tags: Iterable[str] = (),
        labels: Mapping[str, Any] | None = None,
        profile: Mapping[str, Any] | None = None,
        # список id, подзапрос read-схемы (только PostgreSQL) или предикат от Identity (F5.1)
        among: Select[Any] | Iterable[UUID] | Callable[[Identity], bool] | None = None,
        exclude: Iterable[UUID] = (),
        require_quota: bool = False,
        without_link: str | Iterable[str] | None = None,
        not_target_of: tuple[str, str | None] | None = None,
        is_target_of: tuple[str, str | None] | None = None,
    ) -> CandidateQuery:
        """Фильтры пула + фильтры вызова; `for_operation` компилирует правило операции в выборку.

        `require_quota` добавляет к выборке окна квот операции: аккаунт с исчерпанным окном не выдаётся.
        """
        quotas: tuple[QuotaCharge, ...] = ()
        if for_operation is not None:
            rule = compile_rule(self.service, for_operation)
            standing = rule.standing
            lifecycles = rule.lifecycles
            needs_auth = rule.needs_auth
            factors = rule.required_factors
            if require_quota:
                quotas = tuple(
                    QuotaCharge(for_operation, quota.window_seconds, quota.origin, quota.limit)
                    for quota in self.service.rule(for_operation).quotas
                )
        elif require_quota:
            raise ValidationFailed("require_quota задаётся вместе с for_operation")
        else:
            standing = DEFAULT_STANDING
            lifecycles = frozenset({Lifecycle.READY})
            needs_auth = True
            factors = frozenset[str]()
        merged_labels = {**self.labels, **validate_labels(labels or {})}
        merged_profile = {**self.profile, **(profile or {})}
        _check_profile_filter(self.service, merged_profile)
        profile_equals = []
        profile_contains = {}
        for key, value in merged_profile.items():
            field = self.service.fields.get(f"profile.{key}")
            if value is not None and field is not None and field.kind in TYPED_EQUALITY_KINDS:
                profile_equals.append(profile_equality(self.service.profile, field, value))
            else:
                profile_contains[key] = value
        return CandidateQuery(
            service=self.service.name,
            standing=frozenset(standing),
            needs_auth=needs_auth,
            lifecycles=lifecycles,
            required_factors=frozenset(factors),
            tags=self.tags | frozenset(normalize_tag(tag) for tag in tags),
            labels=merged_labels or None,
            profile=_expand_profile_filter(profile_contains) or None,
            profile_equals=tuple(profile_equals),
            among=among,
            exclude=frozenset(exclude),
            max_holders=self.service.max_holders,
            pool=self.name,
            pool_max_holders=self.max_holders,
            proxy_wait=bool(
                self.proxy_policy
                and self.proxy_policy.sticky is not False
                and self.proxy_policy.on_proxy_down is ProxyDownPolicy.WAIT
            ),
            proxy_enabled=self.proxy_policy is not None and self.proxy_policy.sticky is not False,
            quotas=quotas,
            without_link=frozenset([without_link] if isinstance(without_link, str) else (without_link or ())),
            not_target_of=not_target_of,
            is_target_of=is_target_of,
        )

    def lease(
        self,
        *,
        for_operation: str | None = None,
        tags: Iterable[str] = (),
        labels: Mapping[str, Any] | None = None,
        profile: Mapping[str, Any] | None = None,
        # список id, подзапрос read-схемы (только PostgreSQL) или предикат от Identity (F5.1)
        among: Select[Any] | Iterable[UUID] | Callable[[Identity], bool] | None = None,
        exclude: Iterable[UUID] = (),
        without_link: str | Iterable[str] | None = None,
        not_target_of: tuple[str, str | None] | None = None,
        is_target_of: tuple[str, str | None] | None = None,
        wait: timedelta | float | None = None,
        idempotency_key: str | None = None,
        on_lost: OnLost | None = None,
        on_yield_requested: Callable[[], Any] | None = None,
        purpose: str | None = None,
        ref: str | None = None,
        max_hold: timedelta | None = None,
        require_quota: bool = False,
        keep_free: int | None = None,
        priority: int | None = None,
    ) -> AbstractAsyncContextManager[Lease[TCreds, TSession]]:
        """`async with pool.lease(for_operation=..., wait=...) as lease:` — захват, heartbeat, освобождение.

        `for_operation` отбирает только допустимые для операции identity; `tags`/`labels`/`profile`
        сужают фильтры пула; `exclude` — не выдавать эти id; `wait` — ждать освобождения, иначе
        `LeaseUnavailable`; `idempotency_key` — повтор вернёт ту же живую аренду; `on_lost` —
        колбэк при потере аренды; `purpose` — метка вида работы (по умолчанию из пула), `ref` —
        ссылка на задачу: оба значения видны в истории, событиях и админке; `max_hold` — потолок
        удержания: после него аренда не продлевается и держатель получает `LeaseLost("max_hold")`;
        `require_quota` (вместе с `for_operation`) — не выдавать аккаунты с исчерпанной квотой операции.
        """
        from identity_hub.lease import lease_scope

        return lease_scope(
            self,
            on_lost,
            on_yield_requested,
            for_operation=for_operation,
            tags=tags,
            labels=labels,
            profile=profile,
            among=among,
            exclude=exclude,
            without_link=without_link,
            not_target_of=not_target_of,
            is_target_of=is_target_of,
            wait=wait,
            idempotency_key=idempotency_key,
            purpose=purpose,
            ref=ref,
            max_hold=max_hold,
            require_quota=require_quota,
            keep_free=keep_free,
            priority=priority,
        )

    async def acquire(
        self,
        *,
        for_operation: str | None = None,
        tags: Iterable[str] = (),
        labels: Mapping[str, Any] | None = None,
        profile: Mapping[str, Any] | None = None,
        # список id, подзапрос read-схемы (только PostgreSQL) или предикат от Identity (F5.1)
        among: Select[Any] | Iterable[UUID] | Callable[[Identity], bool] | None = None,
        exclude: Iterable[UUID] = (),
        without_link: str | Iterable[str] | None = None,
        not_target_of: tuple[str, str | None] | None = None,
        is_target_of: tuple[str, str | None] | None = None,
        wait: timedelta | float | None = None,
        idempotency_key: str | None = None,
        query: CandidateQuery | None = None,
        purpose: str | None = None,
        ref: str | None = None,
        max_hold: timedelta | None = None,
        require_quota: bool = False,
        keep_free: int | None = None,
        priority: int | None = None,
    ) -> Lease[TCreds, TSession]:
        """Низкоуровневый захват без heartbeat; обычный путь — `async with pool.lease(...)`.

        `query` — готовый отбор кандидатов (служебные пулы входа и проб).
        """
        from identity_hub.lease import acquire

        return await acquire(
            self,
            for_operation=for_operation,
            tags=tags,
            labels=labels,
            profile=profile,
            among=among,
            exclude=exclude,
            without_link=without_link,
            not_target_of=not_target_of,
            is_target_of=is_target_of,
            wait=wait,
            idempotency_key=idempotency_key,
            query=query,
            purpose=purpose,
            ref=ref,
            max_hold=max_hold,
            require_quota=require_quota,
            keep_free=keep_free,
            priority=priority,
        )

    def lease_options(
        self,
        *,
        purpose: str | None,
        ref: str | None,
        max_hold: timedelta | None = None,
        priority: int | None = None,
    ) -> LeaseOptions:
        """Свойства новой аренды: значения вызова поверх значений пула, проверенные и очищенные."""
        hold = check_max_hold(max_hold, self.timing) if max_hold is not None else self.max_hold
        if priority is not None and not self.exclusive:
            raise ValidationFailed(
                "priority поддерживается только при лимите сервиса в одного держателя (max_holders=1)"
            )
        return LeaseOptions(
            purpose=check_purpose(purpose) if purpose is not None else self.purpose,
            ref=check_ref(ref) if ref is not None else None,
            max_hold_seconds=hold.total_seconds() if hold is not None else None,
            priority=check_priority(priority) if priority is not None else self.priority,
        )

    async def capacity(self) -> int:
        """Сколько identity пула можно выдать прямо сейчас; события `pool.capacity.low/empty`
        пишутся при смене состояния (FR-13.3, D-119)."""
        return await self._check_capacity()

    async def capacity_detail(self) -> PoolCapacity:
        """Точная свободная ёмкость и часть, удерживаемая резервом."""
        async with self.space._tx(own=True) as tx:
            query = self.candidate_query()
            free = await tx.count_candidates(query, 1_000_000)
            effective = await self._effective_reserve(tx, query, self.reserve)
        reserved = min(free, effective)
        return PoolCapacity(free=free, reserved=reserved, available=free - reserved)

    async def eligible_count(
        self,
        *,
        for_operation: str | None = None,
        among: Select[Any] | Iterable[UUID] | Callable[[Identity], bool] | None = None,
        require_quota: bool = False,
        limit: int = 1_000_000,
    ) -> EligibleCapacity:
        """Полная пригодная ёмкость: свободные плюс находящиеся под живой арендой.

        Каждый внутренний счётчик ограничен ``limit``. Результат, равный или превышающий
        ``limit``, следует считать насыщенным, а не точным размером всего парка.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValidationFailed("limit должен быть положительным целым числом")
        if callable(among):
            among = await _matching_ids(self, among)
        query = self.candidate_query(
            for_operation=for_operation,
            among=among,
            require_quota=require_quota,
        )
        async with self.space._tx(own=True) as tx:
            return await self._eligible_capacity(tx, query, limit)

    async def _eligible_capacity(self, tx: Any, query: CandidateQuery, limit: int) -> EligibleCapacity:
        free = await tx.count_candidates(query, limit)
        leased = await tx.count_live_candidates(query, limit)
        eligible = free + leased
        effective = await self._effective_reserve(tx, query, self.reserve)
        reserved = min(eligible, effective)
        return EligibleCapacity(
            eligible=eligible,
            free=free,
            leased=leased,
            reserved=reserved,
            allocatable=eligible - reserved,
        )

    async def _effective_reserve(self, tx: Any, query: CandidateQuery, reserve: int) -> int:
        if reserve == 0 or self.reserve_strict:
            return reserve
        total = await tx.count_candidates(replace(query, any_lease=True), reserve + 1)
        return 0 if total <= reserve else reserve

    async def _check_capacity(self) -> int:
        """Свободная ёмкость пула; `pool.capacity.low/empty` — при смене состояния (FR-13.3, D-119)."""
        threshold = self.capacity_low or 0
        async with self.space._tx(own=True) as tx:
            query = self.candidate_query()
            free = await tx.count_candidates(query, threshold + self.reserve + 1)
            effective = await self._effective_reserve(tx, query, self.reserve)
            available = max(0, free - effective)
            state = "empty" if available == 0 else ("low" if available <= threshold else "ok")
            owner = self._capacity_owner or self
            previous_state = owner._capacity_state
            if state != previous_state:
                if state == "ok":
                    capacity = await self._eligible_capacity(tx, query, 1_000_000)
                    await self.space._emit(
                        tx,
                        EventDraft(
                            "pool.capacity.ok",
                            actor=self.holder,
                            service=self.service.name,
                            data={
                                "pool": self.name,
                                "previous_state": previous_state,
                                "eligible": capacity.eligible,
                                "free": capacity.free,
                            },
                        ),
                    )
                else:
                    await self.space._emit(
                        tx,
                        EventDraft(
                            f"pool.capacity.{state}",
                            actor=self.holder,
                            service=self.service.name,
                            data={"pool": self.name, "available": available, "threshold": self.capacity_low},
                        ),
                    )
                owner._capacity_state = state
        record_metric(
            self.space.hub.metrics,
            "gauge",
            "identity_hub_pool_available",
            available,
            space=self.space.slug,
            service=self.service.name,
            pool=self.name,
        )
        return available

    async def _pick(self, **filters: Any) -> IdentityRow | None:
        """Выбрать кандидата в короткой транзакции (без захвата аренды) — для проверки фильтров."""
        query = self.candidate_query(**filters)
        async with self.space._tx(own=True) as tx:
            return await tx.pick_candidate(query)


async def _matching_ids(pool: Pool[Any, Any], predicate: Callable[[Identity], bool]) -> list[UUID]:
    """Развернуть предикат ``among`` в id тем же способом для подсчёта и аренды."""
    from identity_hub.api.identities import IdentityFilter

    matched: list[UUID] = []
    after: str | None = None
    while True:
        page = await pool.space.identities.list(  # type: ignore[attr-defined]
            IdentityFilter(service=pool.service.name), limit=500, after=after
        )
        matched.extend(identity.id for identity in page.items if predicate(identity))
        if page.next_cursor is None:
            return matched
        after = page.next_cursor


def _check_profile_filter(service: Service[Any, Any], profile: Mapping[str, Any]) -> None:
    unknown = set(profile) - service.filterable_profile
    unknown.update(
        path
        for path in profile
        if (field := service.fields.get(f"profile.{path}")) and field.kind == "binary"
    )
    if unknown:
        raise ValidationFailed(f"фильтр профиля: поля не объявлены filterable: {sorted(unknown)}")


def _expand_profile_filter(profile: Mapping[str, Any]) -> dict[str, Any]:
    return expand_profile_filter((tuple(path.split(".")), value) for path, value in profile.items())


class PoolsMixin:
    async def _revoke_lease(
        self: Any,
        identity_id: UUID | None,
        *,
        reason: str,
        actor: str,
        lease_id: UUID | None = None,
    ) -> bool:
        """Отозвать аренды аккаунта или одну аренду по `lease_id` (FR-6.9, D-355).

        Воркер теряет аренду на ближайшем heartbeat. Записи отозванной эксклюзивной аренды
        отклоняются по fencing, неэксклюзивной — по отсутствию её строки. False — живой аренды не было.
        """
        if not reason:
            raise ValidationFailed("отзыв аренды требует причину")
        async with self._tx(own=True) as tx:
            if identity_id is None:
                assert lease_id is not None
                target = await tx.lease_by_id(lease_id)
                if target is None:
                    return False
                identity_id = target.identity_id
            row = await self._identity(tx, identity_id)
            revoked = await tx.revoke_leases(identity_id, lease_id=lease_id)
            if not revoked:
                return False
            await self._emit(
                tx,
                *(
                    EventDraft(
                        "lease.revoked",
                        actor=actor,
                        service=row.service,
                        identity_id=identity_id,
                        lease_id=lease.lease_id,
                        data={"pool": lease.pool, "holder": lease.holder, "reason": reason},
                    )
                    for lease in revoked
                ),
            )
        # после коммита: аренды этого процесса узнают об отзыве сразу, а не на следующем heartbeat
        for lease in revoked:
            live = self.hub._live_leases.get(lease.lease_id)
            if live is not None:
                live._revoked_elsewhere()
        return True

    def _pool(
        self: Any,
        name: str,
        *,
        service: Service[TCreds, TSession] | str,
        tags: Iterable[str] = (),
        labels: Mapping[str, Any] | None = None,
        profile: Mapping[str, Any] | None = None,
        pacing: Pacing | None = None,
        proxy_policy: ProxyPolicy | None = None,
        ttl: timedelta | None = None,
        heartbeat: timedelta | None = None,
        safety_margin: timedelta | None = None,
        holder: str | None = None,
        capacity_low: int | None = None,
        stats_flush: timedelta | None = None,
        purpose: str | None = None,
        max_hold: timedelta | None = None,
        reserve: int = 0,
        reserve_strict: bool = False,
        priority: int = 0,
        yield_grace: timedelta | None = None,
        max_holders: int | None = None,
    ) -> Pool[TCreds, TSession]:
        defaults = LeaseTiming()
        timing = LeaseTiming(
            ttl=ttl or defaults.ttl,
            heartbeat=heartbeat or defaults.heartbeat,
            safety_margin=safety_margin or defaults.safety_margin,
            stats_flush=stats_flush or defaults.stats_flush,
        )
        return Pool(
            space=self,
            name=name,
            service=self.hub.service(service),
            tags=frozenset(normalize_tag(tag) for tag in tags),
            labels=dict(labels or {}),
            profile=dict(profile or {}),
            pacing=pacing,
            proxy_policy=proxy_policy,
            timing=timing,
            holder=holder or default_holder(),
            capacity_low=capacity_low,
            purpose=purpose,
            max_hold=max_hold,
            reserve=reserve,
            reserve_strict=reserve_strict,
            priority=priority,
            yield_grace=yield_grace,
            max_holders=max_holders,
        )
