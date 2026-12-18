"""Замена неработающих прокси: срок из правил, команда «заменить сейчас», расчёт последствий правил.

Команда и её расчёт выполняются одной функцией `replace_down` в одной транзакции. Расчёт
(`dry_run`) откатывает транзакцию после выполнения, поэтому показывает ровно то, что сделала бы
команда при том же состоянии базы.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from identity_hub.enums import AccountStatus, LeaseUnavailableReason
from identity_hub.errors import LeaseUnavailable, ValidationFailed
from identity_hub.events import EventDraft
from identity_hub.proxy_allocator import choose_candidate, lock_identity_proxy_rows, rebind
from identity_hub.proxy_issuance import accessible, managed, replacement_due, selection_for
from identity_hub.store.base import SearchFilter
from identity_hub.store.facets import FacetFilters

if TYPE_CHECKING:
    from identity_hub._space import SpaceBase
    from identity_hub.pool import Pool
    from identity_hub.store.base import StoreTx

__all__ = ["ProxyReplacement", "ProxyReplacementChange", "ProxyRulesImpact"]

# Сколько аккаунтов помещается на новый прокси, если правила не задают число: общий предел
# прокси по умолчанию (`proxies.create(max_identities=3)`).
DEFAULT_ACCOUNTS_PER_PROXY = 3
_IMPACT_TIMEOUT_MS = 5_000
_ISSUED = frozenset(
    {AccountStatus.WORKING.value, AccountStatus.NEEDS_LOGIN.value, AccountStatus.PAUSED.value}
)


@dataclass(frozen=True, slots=True)
class ProxyReplacementChange:
    """Аккаунт и его прежний и новый прокси."""

    identity_id: UUID
    from_proxy_id: UUID
    to_proxy_id: UUID


@dataclass(frozen=True, slots=True)
class ProxyReplacement:
    """Итог или расчёт `proxies.replace_down`.

    `affected` — аккаунты сервиса с включённым неработающим прокси, `replaced` получили новый,
    `kept` остались на прежнем. `free_slots` — свободные подходящие места до замены, `None` —
    без предела. `oldest_down_since` — самый ранний `down_since` среди их прокси.
    """

    affected: int
    replaced: int
    kept: int
    free_slots: int | None
    after_hours: float | None
    oldest_down_since: datetime | None
    changes: tuple[ProxyReplacementChange, ...]
    dry_run: bool


@dataclass(frozen=True, slots=True)
class ProxyRulesImpact:
    """Расчёт правил до сохранения.

    `gain` — аккаунты, которые получат прокси при следующей выдаче (без пары в статусах `working`,
    `needs_login`, `paused` или с неработающей парой после срока замены); `lose` — потеряют пару
    по действию `unbind` для своего статуса или из-за режима `unbound`; `waiting` — будут ждать, потому что
    подходящих мест нет; `missing_proxies` — сколько прокси не хватает им; `free_slots` —
    свободные подходящие места, `None` — без предела.
    """

    gain: int
    lose: int
    waiting: int
    missing_proxies: int
    free_slots: int | None


async def target_groups(tx: StoreTx, pool: Pool[Any, Any]) -> list[str]:
    """Группы правил, из которых выдача может назначить новый прокси этому сервису."""
    policy = pool.proxy_policy
    if policy is None:
        return []
    result = []
    for name in pool._proxy_rules.rules.groups or ():
        group = await tx.proxy_group(name)
        # С правилами подтверждения выдача выбирает только в группах со строгим учётом мест.
        if accessible(group, pool.service.name) and (policy.binding is None or managed(group)):
            result.append(name)
    return result


async def free_slots(tx: StoreTx, pool: Pool[Any, Any]) -> int | None:
    """Свободные подходящие места по правилам пула; та же выборка, что у выдачи."""
    policy = pool.proxy_policy
    if policy is None:
        return 0
    selection = selection_for(pool)
    total = 0
    for name in await target_groups(tx, pool):
        free = await tx.proxy_free_slots(name, policy.max_identities, selection=selection)
        if free is None:
            return None
        total += free
    return total


async def replace_down(
    space: SpaceBase, tx: StoreTx, pool: Pool[Any, Any], *, actor: str, reason: str, dry_run: bool
) -> ProxyReplacement:
    """Перевести аккаунты с неработающих прокси на свободные подходящие, пока места есть.

    Блокировки по `lock-order.md`: все аккаунты пачки, затем все прокси целевых групп и прежние
    прокси аккаунтов. Выдача, которая ждёт те же прокси, после фиксации видит занятые места.
    Аккаунт в аренде получает новую пару сразу, а текущая аренда дорабатывает на прежнем прокси:
    новый прокси достанется следующей аренде.
    """
    policy = pool.proxy_policy
    rule = pool._proxy_rules.rules.replacement
    after_hours = rule.after_hours if rule is not None else None
    if policy is None or policy.sticky is False:
        return ProxyReplacement(0, 0, 0, await free_slots(tx, pool), after_hours, None, (), dry_run)
    service = pool.service.name
    groups = await target_groups(tx, pool)
    candidates = await tx.proxy_down_bindings(service)
    targets = [proxy.id for name in groups for proxy in await tx.proxy_group_proxies(name)]
    await lock_identity_proxy_rows(tx, [row.identity_id for row in candidates], additional_proxy_ids=targets)
    locked = {row.identity_id for row in candidates}
    rows = [row for row in await tx.proxy_down_bindings(service) if row.identity_id in locked]
    oldest = min((row.down_since for row in rows if row.down_since is not None), default=None)
    rows.sort(key=lambda row: (row.down_since is None, row.down_since or datetime.min, row.identity_id))
    available = await free_slots(tx, pool)
    selection = selection_for(pool)
    changes: list[ProxyReplacementChange] = []
    for row in rows:
        if any(
            allocation.state == "reserved"
            for allocation in await tx.proxy_allocations(identity_id=row.identity_id)
        ):
            continue  # Идёт проверка новой пары: её исход решит аренда.
        target = None
        for name in groups:
            target = await choose_candidate(tx, name, policy.max_identities, selection)
            if target is not None:
                break
        if target is None:
            break  # Мест больше нет: остальные аккаунты остаются на прежних прокси.
        await rebind(
            tx, row.identity_id, target.id, expected_binding_id=row.allocation_id, source="replacement"
        )
        changes.append(ProxyReplacementChange(row.identity_id, row.proxy_id, target.id))
        await space._emit(
            tx,
            EventDraft(
                "proxy.binding.changed",
                actor=actor,
                service=service,
                identity_id=row.identity_id,
                proxy_id=target.id,
                data={
                    "from_proxy_id": str(row.proxy_id),
                    "to_proxy_id": str(target.id),
                    "reason": reason,
                    "pool": target.pool,
                },
            ),
        )
    return ProxyReplacement(
        len(rows),
        len(changes),
        len(rows) - len(changes),
        available,
        after_hours,
        oldest,
        tuple(changes),
        dry_run,
    )


async def assign_by_rules(
    space: SpaceBase,
    tx: StoreTx,
    pool: Pool[Any, Any],
    identity_id: UUID,
    *,
    groups: list[str],
    actor: str,
    reason: str,
) -> UUID:
    """Назначить аккаунту прокси по правилам сервиса, как при выдаче; вернуть id прокси.

    Вызывающий заранее заблокировал аккаунт, его прокси и все прокси групп `groups`
    (`lock-order.md`). Текущая пара считается занятой; если выбран текущий прокси, пара не
    меняется и события нет.
    Мест нет — `LeaseUnavailable` (`no_resource_available`).
    """
    policy = pool.proxy_policy
    if policy is None or policy.sticky is False:
        raise ValidationFailed(f"сервис {pool.service.name} не закрепляет прокси за аккаунтом")
    if not groups:
        raise ValidationFailed(f"у сервиса {pool.service.name} нет доступных групп прокси")
    if any(
        allocation.state == "reserved" for allocation in await tx.proxy_allocations(identity_id=identity_id)
    ):
        raise ValidationFailed("идёт проверка новой пары аккаунта: дождитесь окончания аренды")
    selection = selection_for(pool)
    target = None
    for name in groups:
        target = await choose_candidate(tx, name, policy.max_identities, selection)
        if target is not None:
            break
    if target is None:
        raise LeaseUnavailable(
            "нет свободного подходящего прокси по правилам сервиса", reason=LeaseUnavailableReason.NO_PROXY
        )
    previous, claimed = await rebind(tx, identity_id, target.id)
    if previous != claimed:
        await space._emit(
            tx,
            EventDraft(
                "proxy.binding.changed",
                actor=actor,
                service=pool.service.name,
                identity_id=identity_id,
                proxy_id=claimed,
                data={
                    "from_proxy_id": str(previous) if previous else None,
                    "to_proxy_id": str(claimed),
                    "reason": reason,
                    "pool": target.pool,
                },
            ),
        )
    return claimed


async def rules_impact(space: SpaceBase, pool: Pool[Any, Any]) -> ProxyRulesImpact:
    """Последствия правил пула для аккаунтов сервиса в пространстве, без записи."""
    service = pool.service.name
    policy = pool.proxy_policy
    paired = await _count(space, SearchFilter(services=frozenset({service}), has_proxy=True))
    async with space._tx(own=True) as tx:
        available = await free_slots(tx, pool)
        if policy is None or policy.sticky is False:
            return ProxyRulesImpact(0, paired, 0, 0, available)
        now = await tx.now()
        rule = pool._proxy_rules.rules.replacement
        due = 0
        for row in await tx.proxy_down_bindings(service):
            proxy = await tx.get_proxy(row.proxy_id)
            due += proxy is not None and replacement_due(proxy, rule, now)
    statuses = pool._proxy_rules.rules.account_status
    unbind = frozenset(
        status.value
        for status in AccountStatus
        if statuses is not None and getattr(statuses, status) == "unbind"
    )
    lose = (
        await _count(
            space, SearchFilter(services=frozenset({service}), has_proxy=True, account_status=unbind)
        )
        if unbind
        else 0
    )
    # Выведенные и заблокированные аккаунты не выдаются и прокси не получат.
    waiting_statuses = _ISSUED - unbind
    need = (
        await _count(
            space,
            SearchFilter(services=frozenset({service}), has_proxy=False, account_status=waiting_statuses),
        )
        if waiting_statuses
        else 0
    )
    return _impact(need, due, lose, available, pool)


def _impact(need: int, due: int, lose: int, available: int | None, pool: Pool[Any, Any]) -> ProxyRulesImpact:
    assignment = pool._proxy_rules.rules.assignment
    per_proxy = (assignment.service_limit if assignment is not None else None) or DEFAULT_ACCOUNTS_PER_PROXY
    if available is None:
        return ProxyRulesImpact(need + due, lose, 0, 0, None)
    waiting = max(0, need - available)
    return ProxyRulesImpact(
        min(need + due, available), lose, waiting, math.ceil(waiting / per_proxy), available
    )


async def _count(space: SpaceBase, flt: SearchFilter) -> int:
    total, _ = await space.hub._store.account_facet_counts(
        await space.ref(), FacetFilters.split(flt, ()), timeout_ms=_IMPACT_TIMEOUT_MS
    )
    return total
