"""Срок замены неработающего прокси, «заменить сейчас», расчёт правил и удаление старых прокси."""

from datetime import timedelta
from uuid import UUID

import pytest
from tests.fixtures.api import register

from identity_hub import (
    ProxyAssignmentRule,
    ProxyPolicy,
    ProxyReplacementRule,
    ProxyRules,
    ProxyStatus,
    SpaceHandle,
)

pytestmark = pytest.mark.conformance


async def _account(space: SpaceHandle, name: str, lifecycle: str = "ready") -> UUID:
    result = await register(
        space, service="fake_tg", external_ref=name, lifecycle=lifecycle, session={"auth_key": "k"}
    )
    return result.identity_id


async def _group(space: SpaceHandle, accounting: str) -> None:
    if accounting == "allocations":
        await space.proxies.create_group("g", title="Группа")


async def _down(space: SpaceHandle, proxy_id: UUID, *, hours: float) -> None:
    await space.proxies.override(proxy_id, ProxyStatus.DEAD, reason="не отвечает", actor="test")
    async with space._tx() as tx:
        await tx.update_proxy(proxy_id, {"down_since": await tx.now() - timedelta(hours=hours)})


async def _binding(space: SpaceHandle, identity_id: UUID) -> UUID | None:
    async with space._tx() as tx:
        rows = await tx.proxy_bindings(identity_id=identity_id)
    return rows[0].proxy_id if rows else None


@pytest.mark.parametrize("accounting", ["bindings", "allocations"])
async def test_down_proxy_is_replaced_only_after_deadline(space: SpaceHandle, accounting: str) -> None:
    await _group(space, accounting)
    old = await space.proxies.create("http://old.example:80", group="g", max_identities=None)
    identity = await _account(space, "a")
    pool = space.pools.define("p", service="fake_tg", proxy_policy=ProxyPolicy(group="g"))
    async with pool.lease(among=[identity]) as lease:
        assert lease.proxy_id == old.id

    # «Не заменять» по умолчанию (D-378): пара остаётся, даже если подходящий прокси есть.
    await _down(space, old.id, hours=1000)
    spare = await space.proxies.create("http://spare.example:80", group="g", max_identities=None)
    async with pool.lease(among=[identity]) as lease:
        assert lease.proxy_id == old.id

    snapshot = await space.proxies.get_rules("fake_tg")
    await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(replacement=ProxyReplacementRule(after_hours=24)),
        revision=snapshot.revision,
        actor="test",
    )
    await _down(space, old.id, hours=23)
    async with pool.lease(among=[identity]) as lease:
        assert lease.proxy_id == old.id
    await _down(space, old.id, hours=25)
    async with pool.lease(among=[identity]) as lease:
        assert lease.proxy_id == spare.id
    assert await _binding(space, identity) == spare.id


@pytest.mark.parametrize("accounting", ["bindings", "allocations"])
async def test_overdue_proxy_stays_without_suitable_replacement(space: SpaceHandle, accounting: str) -> None:
    await _group(space, accounting)
    old = await space.proxies.create("http://old.example:80", group="g", max_identities=None)
    await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(groups=("g",), replacement=ProxyReplacementRule(after_hours=1)),
        revision=0,
        actor="test",
    )
    identity = await _account(space, "a")
    pool = space.pools.define("p", service="fake_tg")
    async with pool.lease(among=[identity]) as lease:
        assert lease.proxy_id == old.id
    await _down(space, old.id, hours=5)
    busy = await space.proxies.create("http://busy.example:80", group="g", max_identities=1)
    await space.proxies.rebind(await _account(space, "b"), busy.id, reason="занят", actor="test")
    async with pool.lease(among=[identity]) as lease:
        assert lease.proxy_id == old.id
    assert await _binding(space, identity) == old.id


@pytest.mark.parametrize("accounting", ["bindings", "allocations"])
async def test_replace_down_does_exactly_what_dry_run_showed(space: SpaceHandle, accounting: str) -> None:
    await _group(space, accounting)
    down = await space.proxies.create("http://down.example:80", group="g", max_identities=None)
    working = await space.proxies.create("http://working.example:80", group="g", max_identities=None)
    accounts = [await _account(space, ref) for ref in ("a", "b", "c")]
    for identity in accounts:
        await space.proxies.rebind(identity, down.id, reason="начало", actor="test")
    steady = await _account(space, "steady")
    await space.proxies.rebind(steady, working.id, reason="начало", actor="test")
    await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(groups=("g",), assignment=ProxyAssignmentRule(mode="one_to_one")),
        revision=0,
        actor="test",
    )
    spares = {
        (await space.proxies.create(f"http://spare{n}.example:80", group="g", max_identities=None)).id
        for n in range(2)
    }
    await _down(space, down.id, hours=2)
    pool = space.pools.define("p", service="fake_tg")
    leased = await pool.acquire(among=[accounts[0]])
    assert leased.proxy_id == down.id

    plan = await space.proxies.replace_down("fake_tg", actor="admin", dry_run=True)
    assert (plan.affected, plan.replaced, plan.kept, plan.free_slots, plan.dry_run) == (3, 2, 1, 2, True)
    assert plan.after_hours is None and plan.oldest_down_since is not None
    assert {change.to_proxy_id for change in plan.changes} == spares
    assert [await _binding(space, identity) for identity in accounts] == [down.id] * 3

    done = await space.proxies.replace_down("fake_tg", actor="admin")
    assert (done.affected, done.replaced, done.kept, done.free_slots, done.dry_run) == (3, 2, 1, 2, False)
    assert done.changes == plan.changes
    for change in done.changes:
        assert await _binding(space, change.identity_id) == change.to_proxy_id
    assert await _binding(space, steady) == working.id

    # Аренда дорабатывает на прежнем прокси, следующая получает новую пару.
    assert leased.proxy_id == down.id
    await leased.release()
    if accounts[0] in {change.identity_id for change in done.changes}:
        async with pool.lease(among=[accounts[0]]) as lease:
            assert lease.proxy_id in spares

    again = await space.proxies.replace_down("fake_tg", actor="admin")
    assert (again.affected, again.replaced, again.kept, again.free_slots) == (1, 0, 1, 0)


async def test_rules_impact_is_counted_before_saving(space: SpaceHandle) -> None:
    for n in range(2):
        await space.proxies.create(f"http://p{n}.example:80", group="g", max_identities=None)
    for ref in ("a", "b", "c", "d"):
        await _account(space, ref)
    await _account(space, "retired", lifecycle="retired")
    paired = await _account(space, "paired")
    taken = await space.proxies.create("http://taken.example:80", group="g", max_identities=None)
    await space.proxies.rebind(paired, taken.id, reason="начало", actor="test")

    planned = await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(groups=("g",), assignment=ProxyAssignmentRule(mode="one_to_one")),
        revision=0,
        actor="admin",
        dry_run=True,
    )
    assert planned.impact is not None
    assert (planned.impact.gain, planned.impact.lose, planned.impact.waiting) == (2, 0, 2)
    assert (planned.impact.missing_proxies, planned.impact.free_slots) == (2, 2)
    current = await space.proxies.get_rules("fake_tg", impact=True)
    assert current.revision == 0 and current.rules.groups == ()
    assert current.impact is not None and current.impact.free_slots == 0

    unbound = await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(groups=("g",), assignment=ProxyAssignmentRule(mode="unbound")),
        revision=0,
        actor="admin",
        dry_run=True,
    )
    assert unbound.impact is not None and (unbound.impact.lose, unbound.impact.gain) == (1, 0)

    many = await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(groups=("g",), assignment=ProxyAssignmentRule(mode="many_to_one", accounts_per_proxy=3)),
        revision=0,
        actor="admin",
        dry_run=True,
    )
    assert many.impact is not None
    assert (many.impact.gain, many.impact.waiting, many.impact.free_slots) == (4, 0, 8)


async def test_delete_down_removes_only_unused_broken_proxies(space: SpaceHandle) -> None:
    unused = await space.proxies.create("http://unused.example:80", group="g")
    quarantined = await space.proxies.create("http://quarantined.example:80", group="g")
    used = await space.proxies.create("http://used.example:80", group="g")
    alive = await space.proxies.create("http://alive.example:80", group="g")
    other = await space.proxies.create("http://other.example:80", group="other")
    await space.proxies.rebind(await _account(space, "a"), used.id, reason="начало", actor="test")
    for proxy in (unused, used, other):
        await space.proxies.override(proxy.id, ProxyStatus.DEAD, reason="не отвечает", actor="test")
    await space.proxies.override(quarantined.id, ProxyStatus.QUARANTINED, reason="ошибки", actor="test")

    result = await space.proxies.delete_down(actor="admin", group="g")
    assert set(result.applied) == {unused.id, quarantined.id} and result.unbound == 0
    remaining = {proxy.id for proxy in (await space.proxies.list()).items}
    assert remaining == {used.id, alive.id, other.id}
