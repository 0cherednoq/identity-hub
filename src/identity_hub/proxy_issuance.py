"""Выдача proxy под lease: общий выбор для legacy и строгого учёта."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from identity_hub.domain.idempotency import LEASE_FAMILY, fingerprint
from identity_hub.enums import LeaseUnavailableReason
from identity_hub.errors import IdempotencyConflict, LeaseUnavailable, ProxyAssignmentConflict
from identity_hub.events import EventDraft
from identity_hub.pool import Pool
from identity_hub.proxy_allocator import (
    ProxyCapacityChanged,
    ProxyGroupEmpty,
    choose_candidate,
    close_use,
    detach,
    lock_identity_proxy_rows,
    reserve,
)
from identity_hub.service import ProxyDownPolicy
from identity_hub.store.base import (
    IdentityRow,
    ProxyAllocationRow,
    ProxyGroupRow,
    ProxyRow,
    ProxySelection,
    StoreTx,
)

if TYPE_CHECKING:
    from identity_hub.proxy_rules import ProxyReplacementRule

_SUBJECT_FINGERPRINT = "allocation_policy_fingerprint"


def assignment_fingerprint(request: dict[str, Any]) -> str:
    """Отпечаток декларации не включает снимок самого ledger (нет рекурсивного hash)."""
    return fingerprint(
        "proxy_assignment", {key: value for key, value in request.items() if key != _SUBJECT_FINGERPRINT}
    )


def validate_subject(request: dict[str, Any], allocation: ProxyAllocationRow) -> bool:
    """Снимок use не получает право на политику, записанную после выдачи."""
    if allocation.policy is None:
        consistent = allocation.policy_fingerprint is None
    else:
        consistent = (
            type(allocation.policy.get("version")) is int
            and allocation.policy.get("version") in {1, 2}
            and allocation.policy_fingerprint == assignment_fingerprint(allocation.policy)
        )
    return (
        consistent
        and type(request.get("version")) is int
        and request.get("version") == 2
        and _SUBJECT_FINGERPRINT in request
        and request[_SUBJECT_FINGERPRINT] == allocation.policy_fingerprint
    )


class ProxyCandidateBlocked(Exception):
    """Нынешняя привязка запрещает выдачу аккаунта."""


@dataclass
class ProxyIssuance:
    proxy: ProxyRow | None = None
    allocation: ProxyAllocationRow | None = None
    request: dict[str, Any] | None = None
    drafts: list[EventDraft] = field(default_factory=list)


def managed(group: ProxyGroupRow | None) -> bool:
    return group is not None and group.capacity_accounting == "allocations"


async def has_managed_group(tx: StoreTx, groups: tuple[str, ...], primary: ProxyGroupRow | None) -> bool:
    if managed(primary):
        return True
    for name in groups[1:]:
        if managed(await tx.proxy_group(name)):
            return True
    return False


def replacement_due(proxy: ProxyRow, rule: ProxyReplacementRule | None, now: datetime) -> bool:
    """Срок замены неработающего включённого прокси истёк. «Не заменять» (`None`) не истекает."""
    return (
        rule is not None
        and rule.after_hours is not None
        and proxy.enabled
        and proxy.status != "alive"
        and proxy.down_since is not None
        and now >= proxy.down_since + timedelta(hours=rule.after_hours)
    )


def accessible(group: ProxyGroupRow | None, service: str) -> bool:
    return group is None or group.access is None or service in group.access


def selection_for(pool: Pool[Any, Any]) -> ProxySelection | None:
    rules = pool._proxy_rules.rules
    assert rules.assignment is not None and rules.filters is not None
    filters, limit = rules.filters, rules.assignment.service_limit
    if limit is None and not (filters.kinds or filters.countries or filters.schemes):
        return None
    return ProxySelection(pool.service.name, limit, filters.kinds, filters.countries, filters.schemes)


def _group(group: ProxyGroupRow | None, name: str) -> dict[str, Any]:
    return {
        "name": name,
        "capacity_accounting": group.capacity_accounting if group else "bindings",
        "revision": group.revision if group else None,
    }


def request_base(pool: Pool[Any, Any], primary: ProxyGroupRow | None) -> dict[str, Any]:
    policy = pool.proxy_policy
    request: dict[str, Any] = {
        "version": 2,
        "service": pool.service.name,
        "service_revision": pool._service_revision,
        "lease_mode": "exclusive" if pool.exclusive else "shared",
        "policy": None
        if policy is None
        else {
            "group": policy.group,
            "sticky": policy.sticky is not False,
            "max_identities": policy.max_identities,
            "on_proxy_down": policy.on_proxy_down,
            "binding": policy.binding.to_dict() if policy.binding else None,
        },
        "primary_group": _group(primary, policy.group) if policy else None,
    }
    rules = pool._proxy_rules.rules
    selection = selection_for(pool)
    if selection is not None or (rules.groups is not None and len(rules.groups) > 1):
        assert rules.filters is not None
        request["selection"] = {
            "groups": list(rules.groups or ()),
            "filters": rules.filters.model_dump(mode="json"),
            "service_limit": selection.service_limit if selection is not None else None,
        }
    return request


def request_snapshot(
    pool: Pool[Any, Any], primary: ProxyGroupRow | None, actual: ProxyGroupRow
) -> dict[str, Any]:
    return {**request_base(pool, primary), "actual_group": _group(actual, actual.name)}


async def validate_replay(
    tx: StoreTx, pool: Pool[Any, Any], primary: ProxyGroupRow | None, request: dict[str, Any]
) -> None:
    actual = request.get("actual_group")
    name = actual.get("name") if isinstance(actual, dict) else None
    if not isinstance(name, str):
        raise IdempotencyConflict(LEASE_FAMILY)
    current = await tx.proxy_group(name)
    subject = request.get(_SUBJECT_FINGERPRINT)
    base = {key: value for key, value in request.items() if key != _SUBJECT_FINGERPRINT}
    if (
        current is None
        or type(request.get("version")) is not int
        or request.get("version") != 2
        or _SUBJECT_FINGERPRINT not in request
        or (
            subject is not None
            and (
                not isinstance(subject, str)
                or len(subject) != 64
                or any(c not in "0123456789abcdef" for c in subject)
            )
        )
        or base != request_snapshot(pool, primary, current)
    ):
        raise IdempotencyConflict(LEASE_FAMILY)


async def issue(
    tx: StoreTx, pool: Pool[Any, Any], candidate: IdentityRow, lease_id: UUID, primary: ProxyGroupRow | None
) -> ProxyIssuance:
    policy = pool.proxy_policy
    if policy is None:
        return ProxyIssuance()
    service = pool.service.name
    groups = pool._proxy_rules.rules.groups or ()
    current = await tx.get_binding(candidate.id) if policy.sticky is not False else None
    current_group = await tx.proxy_group(current.pool) if current else None
    if (
        current is not None
        and not current.issuable
        and (not current.enabled or policy.on_proxy_down is ProxyDownPolicy.WAIT)
    ):
        raise ProxyCandidateBlocked
    reuse = current is not None and (current.issuable or policy.on_proxy_down is None)
    # Срок замены истёк: ищем другой подходящий прокси, а без подходящих остаёмся на прежнем.
    fallback = None
    rule = pool._proxy_rules.rules.replacement
    if (
        reuse
        and current is not None
        and not current.issuable
        and rule is not None
        and rule.after_hours is not None
        and replacement_due(current, rule, await tx.now())
    ):
        reuse, fallback = False, current
    # Opt-in строгой группы переносит прежнюю legacy-пару через резерв, не присваивая ей новый режим.
    if (
        reuse
        and current is not None
        and current.issuable
        and managed(primary)
        and not managed(current_group)
        and current.pool not in groups
        and accessible(primary, service)
    ):
        reuse = False
    chosen = current if reuse else None
    selection = selection_for(pool)
    if reuse and current_group is not None and managed(current_group):
        assert current is not None
        return await _reserve_in_group(tx, pool, candidate, lease_id, primary, current_group, current=current)
    if not reuse:
        # Общая аренда присоединяется к уже используемому резерву даже при наличии мест
        # в более приоритетной группе. Снимок правил проверит reserve под тем же аккаунтом.
        if len(groups) > 1 and not pool.exclusive:
            for row in await tx.proxy_allocations(identity_id=candidate.id):
                if row.state == "reserved" and await tx.proxy_allocation_in_use(row.id):
                    proxy = await tx.get_proxy(row.proxy_id)
                    if proxy is None or proxy.pool not in groups:
                        raise ProxyAssignmentConflict("policy_changed", row.id)
                    groups = (proxy.pool,)
                    break
        for name in groups:
            actual = await tx.proxy_group(name)
            if not accessible(actual, service):
                continue
            if actual is not None and managed(actual):
                try:
                    return await _reserve_in_group(
                        tx, pool, candidate, lease_id, primary, actual, selection=selection
                    )
                except ProxyGroupEmpty:
                    continue
            if policy.binding is None:
                chosen = await choose_candidate(tx, name, policy.max_identities, selection)
                if chosen is not None:
                    break
    if chosen is None and fallback is not None:
        reuse, chosen = True, fallback
        if current_group is not None and managed(current_group):
            return await _reserve_in_group(
                tx, pool, candidate, lease_id, primary, current_group, current=fallback
            )
    if chosen is None:
        raise LeaseUnavailable("no available proxy", reason=LeaseUnavailableReason.NO_PROXY)
    group = chosen.pool
    await lock_identity_proxy_rows(tx, [candidate.id], additional_proxy_ids=[chosen.id])
    for row in await tx.proxy_allocations(identity_id=candidate.id):
        await close_use(tx, row.id)
    chosen = await tx.get_proxy(chosen.id)
    if chosen is None or chosen.pool != group:
        raise ProxyCapacityChanged()
    if reuse or (current is not None and chosen.id == current.id):
        if not chosen.enabled or (not chosen.issuable and policy.on_proxy_down is not None):
            raise ProxyCandidateBlocked()
        return ProxyIssuance(chosen)
    drafts: list[EventDraft] = []
    if (
        await choose_candidate(
            tx, group, policy.max_identities, selection, claim=policy.sticky is not False, proxy_id=chosen.id
        )
        is None
    ):
        raise ProxyCapacityChanged()
    if policy.sticky is not False:
        if current is not None and managed(current_group):
            await detach(tx, candidate.id, cancel_reservations=False)
        await tx.bind_proxy(
            candidate.id, chosen.id, current.id if current and not managed(current_group) else None
        )
        drafts.append(
            EventDraft(
                "proxy.binding.changed",
                actor=pool.holder,
                service=pool.service.name,
                identity_id=candidate.id,
                proxy_id=chosen.id,
                data={
                    "from_proxy_id": str(current.id) if current else None,
                    "to_proxy_id": str(chosen.id),
                    "reason": "rebind" if current else "initial",
                    "pool": chosen.pool,
                },
            )
        )
    return ProxyIssuance(chosen, drafts=drafts)


async def _reserve_in_group(
    tx: StoreTx,
    pool: Pool[Any, Any],
    candidate: IdentityRow,
    lease_id: UUID,
    primary: ProxyGroupRow | None,
    actual: ProxyGroupRow,
    *,
    current: ProxyRow | None = None,
    selection: ProxySelection | None = None,
) -> ProxyIssuance:
    policy = pool.proxy_policy
    assert policy is not None
    request = request_snapshot(pool, primary, actual)
    allocation = await reserve(
        tx,
        candidate.id,
        actual.name,
        owner_lease_id=lease_id,
        proxy_id=current.id if current is not None else None,
        allow_down=current is not None and policy.on_proxy_down is None,
        selection=selection,
        max_identities=policy.max_identities,
        policy_fingerprint=assignment_fingerprint(request),
        policy=request,
    )
    use_request = {**request, _SUBJECT_FINGERPRINT: allocation.policy_fingerprint}
    return ProxyIssuance(await tx.get_proxy(allocation.proxy_id), allocation, use_request)
