"""Блоки правил прокси, их источники и сохранённая ревизия сервиса."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from identity_hub.domain.account_status import BLOCKED_STANDING, STATUS_ORDER
from identity_hub.enums import AuthState, Availability, Lifecycle, Standing
from identity_hub.errors import ValidationFailed
from identity_hub.proxy_assignment import AllOf, AnyOf, ProxyBindingPolicy, RegionIn, StatePredicate
from identity_hub.proxy_metadata import SCHEMES, normalize_country

if TYPE_CHECKING:
    from identity_hub._space import SpaceBase
    from identity_hub.proxy_replacement import ProxyRulesImpact
    from identity_hub.service import ProxyDownPolicy, ProxyPolicy, Service
    from identity_hub.store.base import ServiceProxyPolicyRow, StoreTx

type ProxyRuleBlock = Literal[
    "assignment", "groups", "filters", "account_status", "replacement", "after_unbind"
]
type ProxyRuleSource = Literal["pool", "service", "saved", "pool_initial", "service_initial", "default"]
type _StatusAction = Literal["bind", "hold", "unbind"]

RULE_BLOCKS: tuple[ProxyRuleBlock, ...] = (
    "assignment",
    "groups",
    "filters",
    "account_status",
    "replacement",
    "after_unbind",
)
_CACHE_SECONDS = 5


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProxyAssignmentRule(_Rule):
    """Способ назначения и предел постоянных пар одного сервиса на прокси."""

    mode: Literal["unbound", "one_to_one", "many_to_one"] = "many_to_one"
    accounts_per_proxy: int | None = Field(default=None, strict=True, ge=2)

    @model_validator(mode="after")
    def _check(self) -> ProxyAssignmentRule:
        if self.mode != "many_to_one" and self.accounts_per_proxy is not None:
            raise ValueError("accounts_per_proxy задаётся только для many_to_one")
        return self

    @property
    def service_limit(self) -> int | None:
        return 1 if self.mode == "one_to_one" else self.accounts_per_proxy


class ProxyFilters(_Rule):
    """Допустимые типы, страны и протоколы. Пустой набор допускает все значения."""

    kinds: tuple[Literal["residential", "mobile", "datacenter"], ...] = ()
    countries: tuple[str, ...] = ()
    schemes: tuple[str, ...] = ()

    @field_validator("countries")
    @classmethod
    def _countries(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        try:
            return tuple(normalize_country(value) or value for value in values)
        except ValidationFailed as exc:
            raise ValueError(str(exc)) from None

    @field_validator("schemes")
    @classmethod
    def _schemes(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any(value not in SCHEMES for value in values):
            raise ValueError("неизвестный протокол прокси")
        return values


class ProxyAccountStatusRules(_Rule):
    """Действие для каждого статуса аккаунта (`AccountStatus`).

    `bind` подтверждает новую пару после проверки, в которой аккаунт оказался в этом статусе;
    `hold` ничего не меняет; `unbind` снимает пару, когда аккаунт перешёл в этот статус.
    """

    working: _StatusAction = "hold"
    needs_login: _StatusAction = "hold"
    paused: _StatusAction = "hold"
    banned: _StatusAction = "hold"
    retired: _StatusAction = "hold"


class ProxyReplacementRule(_Rule):
    """Через сколько часов после отказа разрешена замена. None оставляет пару."""

    after_hours: float | None = Field(default=None, strict=True, ge=0, allow_inf_nan=False)


class ProxyAfterUnbindRule(_Rule):
    """Действие после снятия пары."""

    action: Literal["return", "rest", "disable"] = "return"
    rest_hours: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _check(self) -> ProxyAfterUnbindRule:
        if (self.action == "rest") != (self.rest_hours is not None):
            raise ValueError("для действия rest нужно указать rest_hours")
        return self


class ProxyRules(_Rule):
    """Набор целых блоков. None оставляет блок незаданным."""

    assignment: ProxyAssignmentRule | None = None
    groups: tuple[str, ...] | None = None
    filters: ProxyFilters | None = None
    account_status: ProxyAccountStatusRules | None = None
    replacement: ProxyReplacementRule | None = None
    after_unbind: ProxyAfterUnbindRule | None = None

    @field_validator("groups")
    @classmethod
    def _groups(cls, values: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if values is not None and (
            any(not 1 <= len(value) <= 128 for value in values) or len(values) != len(set(values))
        ):
            raise ValueError("группы должны иметь уникальные имена длиной от 1 до 128 символов")
        return values


_DEFAULTS = ProxyRules(
    assignment=ProxyAssignmentRule(),
    groups=(),
    filters=ProxyFilters(),
    account_status=ProxyAccountStatusRules(),
    replacement=ProxyReplacementRule(),
    after_unbind=ProxyAfterUnbindRule(),
)


@dataclass(frozen=True, slots=True)
class ProxyRuleSnapshot:
    """Итоговые правила, источники блоков и ревизия сохранённых настроек.

    `impact` заполняется только в режиме расчёта (`get_rules(impact=True)`, `save_rules(dry_run=True)`).
    """

    rules: ProxyRules
    sources: dict[ProxyRuleBlock, ProxyRuleSource]
    revision: int
    updated_by: str | None
    updated_at: datetime | None
    max_identities: int | None
    on_proxy_down: ProxyDownPolicy | None
    binding: ProxyBindingPolicy | None
    impact: ProxyRulesImpact | None = None


@dataclass(frozen=True, slots=True)
class SavedProxyRules:
    rules: ProxyRules = field(default_factory=ProxyRules)
    revision: int = 0
    updated_by: str | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: ServiceProxyPolicyRow | None) -> SavedProxyRules:
        if row is None:
            return cls()
        return cls(ProxyRules.model_validate(row.settings), row.revision, row.updated_by, row.updated_at)


def declared_blocks(policy: ProxyPolicy | None) -> dict[ProxyRuleBlock, Any]:
    if policy is None:
        return {}
    values = {
        block: getattr(policy.rules, block)
        for block in RULE_BLOCKS
        if policy.rules is not None and getattr(policy.rules, block) is not None
    }
    if policy.group:
        values.setdefault("groups", (policy.group,))
    if policy.sticky is not None or policy.max_identities is not None:
        values.setdefault(
            "assignment", ProxyAssignmentRule(mode="unbound" if policy.sticky is False else "many_to_one")
        )
    if policy.on_proxy_down is not None:
        values.setdefault("replacement", _DEFAULTS.replacement)
    if policy.binding is not None:
        values.setdefault("account_status", _DEFAULTS.account_status)
    return values


def resolve_rules(
    service: ProxyPolicy | None,
    pool: ProxyPolicy | None,
    saved: SavedProxyRules,
    *,
    binding: ProxyBindingPolicy | None,
) -> ProxyRuleSnapshot:
    pool_blocks, service_blocks = declared_blocks(pool), declared_blocks(service)
    initial_pool = pool.initial if pool is not None else frozenset()
    initial_service = service.initial if service is not None else frozenset()
    values: dict[str, Any] = {}
    sources: dict[ProxyRuleBlock, ProxyRuleSource] = {}
    for block in RULE_BLOCKS:
        if block in pool_blocks and block not in initial_pool:
            values[block], sources[block] = pool_blocks[block], "pool"
        elif block in service_blocks and block not in initial_service:
            values[block], sources[block] = service_blocks[block], "service"
        elif (value := getattr(saved.rules, block)) is not None:
            values[block], sources[block] = value, "saved"
        elif block in pool_blocks:
            values[block], sources[block] = pool_blocks[block], "pool_initial"
        elif block in service_blocks:
            values[block], sources[block] = service_blocks[block], "service_initial"
        else:
            values[block], sources[block] = getattr(_DEFAULTS, block), "default"
    code_binding = binding if sources["account_status"] != "saved" else None
    origins = {"pool": pool, "pool_initial": pool, "service": service, "service_initial": service}
    assignment = origins.get(sources["assignment"])
    replacement = origins.get(sources["replacement"])
    return ProxyRuleSnapshot(
        ProxyRules(**values),
        sources,
        saved.revision,
        saved.updated_by,
        saved.updated_at,
        assignment.max_identities if assignment is not None else None,
        replacement.on_proxy_down if replacement is not None else None,
        merge_bindings(code_binding, status_binding(values["account_status"])),
    )


def _status_predicates() -> dict[str, StatePredicate]:
    """Статусы `domain.account_status` в виде условий на регионы, с тем же порядком проверки."""
    active = RegionIn("lifecycle", states=frozenset(Lifecycle) - {Lifecycle.RETIRED})
    unblocked = RegionIn("standing", states=frozenset(Standing) - BLOCKED_STANDING)
    authenticated = RegionIn("auth", states={AuthState.AUTHENTICATED})
    return {
        "retired": RegionIn("lifecycle", states={Lifecycle.RETIRED}),
        "banned": AllOf(active, RegionIn("standing", states=BLOCKED_STANDING)),
        "needs_login": AllOf(
            active, unblocked, RegionIn("auth", states=frozenset(AuthState) - {AuthState.AUTHENTICATED})
        ),
        "paused": AllOf(
            active,
            unblocked,
            authenticated,
            AnyOf(
                RegionIn("lifecycle", states={Lifecycle.PROVISIONING}),
                RegionIn("availability", states=frozenset(Availability) - {Availability.AVAILABLE}),
            ),
        ),
        "working": AllOf(
            RegionIn("lifecycle", states={Lifecycle.READY}),
            unblocked,
            authenticated,
            RegionIn("availability", states={Availability.AVAILABLE}),
        ),
    }


_STATUS_PREDICATES = _status_predicates()


def _any(rules: list[StatePredicate]) -> StatePredicate | None:
    return None if not rules else rules[0] if len(rules) == 1 else AnyOf(*rules)


def status_binding(rules: ProxyAccountStatusRules | None) -> ProxyBindingPolicy | None:
    """Правило подтверждения и снятия пары из действий по статусу. Все `hold` — без правила."""
    if rules is None:
        return None
    bind = [_STATUS_PREDICATES[status] for status in STATUS_ORDER if getattr(rules, status) == "bind"]
    unbind = [_STATUS_PREDICATES[status] for status in STATUS_ORDER if getattr(rules, status) == "unbind"]
    if not bind and not unbind:
        return None
    return ProxyBindingPolicy(
        mode="deferred" if bind else "immediate", bind_when=_any(bind), unbind_when=_any(unbind)
    )


def merge_bindings(
    code: ProxyBindingPolicy | None, status: ProxyBindingPolicy | None
) -> ProxyBindingPolicy | None:
    """`bind_when` и `unbind_when` из кода действуют вместе с действиями по статусу."""
    if code is None or status is None:
        return code or status
    bind = [rule for rule in (code.bind_when, status.bind_when) if rule is not None]
    unbind = [rule for rule in (code.unbind_when, status.unbind_when) if rule is not None]
    return ProxyBindingPolicy(
        mode="deferred" if "deferred" in (code.mode, status.mode) else "immediate",
        bind_when=None if not bind else bind[0] if len(bind) == 1 else AllOf(*bind),
        unbind_when=_any(unbind),
    )


async def service_rules(space: SpaceBase, service: Service[Any, Any], *, tx: StoreTx) -> ProxyRuleSnapshot:
    """Итоговые правила сервиса без пула: код сервиса, сохранённое, значения библиотеки."""
    policy = service.proxy_policy
    saved = await load_saved_rules(space, service.name, tx=tx)
    return resolve_rules(policy, None, saved, binding=policy.binding if policy is not None else None)


async def load_saved_rules(space: SpaceBase, service: str, *, tx: StoreTx | None = None) -> SavedProxyRules:
    """Читает ревизию периодически. Пустая строка политики тоже кэшируется."""
    cache = space.hub._proxy_rules_cache
    started = space.hub.clock.monotonic()
    cached = cache.get(service)
    if cached is not None and started - cached[0] < _CACHE_SECONDS:
        return cached[1]
    if tx is None:
        async with space._tx(own=True) as own:
            row = await own.get_service_proxy_policy(service)
    else:
        row = await tx.get_service_proxy_policy(service)
    result = SavedProxyRules.from_row(row)
    cached = cache.get(service)
    if cached is not None and cached[1].revision > result.revision:
        return cached[1]
    cache[service] = (started, result)
    return result
