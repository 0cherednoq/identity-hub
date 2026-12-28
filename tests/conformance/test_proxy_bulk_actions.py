"""BN8.2: пакетные действия над прокси, проверка выбранных, назначение по правилам, учёт мест."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from tests.fixtures.api import register

from identity_hub import (
    LeaseUnavailable,
    ProxyAssignmentRule,
    ProxyRules,
    ProxyStatus,
    SpaceHandle,
    ValidationFailed,
)
from identity_hub.read.events import EventFilters
from identity_hub.read.proxies import ProxyFilters

pytestmark = pytest.mark.conformance


async def _proxies(space: SpaceHandle, count: int = 3, group: str = "res") -> list[UUID]:
    urls = [f"http://{group}-{n}.example:80" for n in range(count)]
    result = await space.proxies.create_many(urls, group=group)
    return [item.id for item in result.items]


async def _account(space: SpaceHandle, ref: str) -> UUID:
    result = await register(
        space, service="fake_tg", external_ref=ref, lifecycle="ready", session={"auth_key": "k"}
    )
    return result.identity_id


async def _binding(space: SpaceHandle, identity_id: UUID) -> UUID | None:
    async with space._tx() as tx:
        rows = await tx.proxy_bindings(identity_id=identity_id)
    return rows[0].proxy_id if rows else None


async def _events(space: SpaceHandle, type_: str) -> list[Any]:
    return list((await space.admin.event_page(filters=EventFilters(type=type_))).items)


async def test_move_many_moves_and_reports_each(space: SpaceHandle) -> None:
    first, second, _ = await _proxies(space)
    missing = uuid4()

    result = await space.proxies.move_many([first, second, missing], group="dc", actor="ops")

    assert sorted(result.applied) == sorted([first, second])
    assert [(r.key, r.code) for r in result.rejected] == [(missing, "not_found")]
    assert {(await space.proxies.get(proxy_id)).group for proxy_id in (first, second)} == {"dc"}
    moved = [e for e in await _events(space, "proxy.updated") if e.data.get("from_pool") == "res"]
    assert len(moved) == 2
    with pytest.raises(ValidationFailed):
        await space.proxies.move_many([first], group="", actor="ops")


async def test_update_many_sets_kind_and_manual_country(space: SpaceHandle) -> None:
    first, second, _ = await _proxies(space)

    kinds = await space.proxies.update_many([first, second], kind="mobile", actor="ops")
    countries = await space.proxies.update_many([first, uuid4()], country="de", actor="ops")

    assert sorted(kinds.applied) == sorted([first, second]) and kinds.rejected == []
    assert countries.applied == [first] and [r.code for r in countries.rejected] == ["not_found"]
    proxy = await space.proxies.get(first)
    assert (proxy.kind, proxy.country, proxy.country_source) == ("mobile", "DE", "manual")
    cleared = await space.proxies.update_many([first], kind=None, country=None, actor="ops")
    assert cleared.applied == [first]
    proxy = await space.proxies.get(first)
    assert (proxy.kind, proxy.country, proxy.country_source) == (None, None, None)
    with pytest.raises(ValidationFailed):
        await space.proxies.update_many([first], kind="sat", actor="ops")
    with pytest.raises(ValidationFailed):
        await space.proxies.update_many([first], actor="ops")


async def test_set_enabled_many_can_unbind_accounts(space: SpaceHandle) -> None:
    first, second, _ = await _proxies(space)
    bound = await _account(space, "+1")
    await space.proxies.rebind(bound, first, reason="начало", actor="test")

    result = await space.proxies.set_enabled_many(
        [first, second], False, reason="работы", unbind=True, actor="ops"
    )

    assert sorted(result.applied) == sorted([first, second])
    assert await _binding(space, bound) is None
    assert [
        e.identity_id for e in await _events(space, "proxy.binding.changed") if e.data["to_proxy_id"] is None
    ] == [bound]


async def test_recheck_many_checks_working_and_down_proxies(space: SpaceHandle) -> None:
    ok_alive, bad_alive, dead = await _proxies(space)
    await space.proxies.override(dead, ProxyStatus.DEAD, reason="тест", actor="test")
    await space.proxies.disable(ok_alive, reason="пауза", actor="test")
    urls = {await space.proxies.url(proxy_id): proxy_id for proxy_id in (ok_alive, bad_alive, dead)}
    calls: list[UUID] = []

    async def checker(url: str) -> bool:
        calls.append(urls[url])
        return urls[url] != bad_alive

    report = await space.proxies.recheck_many([ok_alive, bad_alive, dead, uuid4()], checker, actor="ops")

    assert report.statuses == {
        ok_alive: ProxyStatus.ALIVE,
        bad_alive: ProxyStatus.QUARANTINED,
        dead: ProxyStatus.ALIVE,
    }
    assert calls.count(dead) == 2  # выход из dead подтверждается второй проверкой
    checked = {proxy_id: await space.proxies.get(proxy_id) for proxy_id in (ok_alive, bad_alive, dead)}
    assert all(proxy.checked_at is not None for proxy in checked.values())
    assert checked[ok_alive].enabled is False  # проверка меняет только здоровье


async def test_recheck_many_ignores_checker_failure_and_outage(space: SpaceHandle) -> None:
    first, second, _ = await _proxies(space)

    async def broken(_url: str) -> bool:
        raise RuntimeError("контрольный адрес недоступен")

    async def all_fail(_url: str) -> bool:
        return False

    for checker in (broken, all_fail):
        report = await space.proxies.recheck_many([first, second], checker, actor="ops")
        assert set(report.statuses.values()) == {ProxyStatus.ALIVE}
    assert [(await space.proxies.get(proxy_id)).checked_at for proxy_id in (first, second)] == [None, None]
    assert len(await _events(space, "proxy.checker.failed")) == 2


async def test_recheck_group_include_alive(space: SpaceHandle) -> None:
    alive, down = await _proxies(space, 2)
    await space.proxies.override(down, ProxyStatus.QUARANTINED, reason="тест", actor="test")

    async def checker(_url: str) -> bool:
        return True

    only_down = await space.proxies.recheck_group("res", checker, actor="ops")
    assert set(only_down.statuses) == {down}
    everything = await space.proxies.recheck_group("res", checker, actor="ops", include_alive=True)
    assert set(everything.statuses) == {alive, down}
    assert (await space.proxies.get(alive)).checked_at is not None


async def test_unbind_many(space: SpaceHandle) -> None:
    (proxy,) = await _proxies(space, 1)
    bound, free = await _account(space, "+1"), await _account(space, "+2")
    await space.proxies.rebind(bound, proxy, reason="начало", actor="test")
    missing = uuid4()

    result = await space.proxies.unbind_many([bound, free, missing], reason="смена", actor="ops")

    assert sorted(result.applied) == sorted([bound, free])
    assert [(r.key, r.code) for r in result.rejected] == [(missing, "not_found")]
    assert await _binding(space, bound) is None
    with pytest.raises(ValidationFailed):
        await space.proxies.unbind_many([bound], reason=" ", actor="ops")


@pytest.mark.parametrize("accounting", ["bindings", "allocations"])
async def test_assign_by_service_rules(space: SpaceHandle, accounting: str) -> None:
    if accounting == "allocations":
        await space.proxies.create_group("g")
    accounts = [await _account(space, ref) for ref in ("+1", "+2", "+3")]
    with pytest.raises(ValidationFailed):
        await space.proxies.assign(accounts[0], reason="кнопка", actor="ops")  # у сервиса нет правил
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
    first = await space.proxies.assign(accounts[0], reason="кнопка", actor="ops")
    assert first in spares and await _binding(space, accounts[0]) == first
    # Предел сервиса «один на прокси» занят самим аккаунтом: повтор переводит его на другой свободный.
    second = await space.proxies.assign(accounts[0], reason="кнопка", actor="ops")
    assert {first, second} == spares

    result = await space.proxies.assign_many([*accounts[1:], uuid4()], reason="пачка", actor="ops")
    assert result.applied == [accounts[1]]  # мест одно: по одному аккаунту на прокси
    assert {r.code for r in result.rejected} == {"no_resource_available", "not_found"}
    assert {await _binding(space, identity) for identity in accounts[:2]} == spares
    changed = [
        e for e in await _events(space, "proxy.binding.changed") if e.data["reason"] in ("кнопка", "пачка")
    ]
    assert len(changed) == 3 and all(e.actor == "ops" for e in changed)
    with pytest.raises(LeaseUnavailable):
        await space.proxies.assign(accounts[2], reason="кнопка", actor="ops")


async def test_configure_group_waits_for_leases(space: SpaceHandle) -> None:
    await space.proxies.create("http://gate.example:80", group="g")
    identity = await _account(space, "+1")
    lease = await space.pools.define("p", service="fake_tg").acquire(among=[identity])

    with pytest.raises(ValidationFailed, match="requires drain"):
        await space.proxies.configure_group("g", capacity_accounting="allocations", actor="ops", reason="r")
    with pytest.raises(ValidationFailed, match="requires drain"):
        await space.proxies.configure_group(
            "g", capacity_accounting="allocations", actor="ops", reason="r", wait=timedelta(seconds=0.3)
        )

    async def release_later() -> None:
        await asyncio.sleep(0.1)
        await lease.release()

    releasing = asyncio.create_task(release_later())
    group = await space.proxies.configure_group(
        "g", capacity_accounting="allocations", actor="ops", reason="r", wait=timedelta(seconds=5)
    )
    await releasing
    assert group.capacity_accounting == "allocations"
    with pytest.raises(ValidationFailed):
        await space.proxies.configure_group(
            "g", capacity_accounting="bindings", actor="ops", reason="r", wait=timedelta(seconds=-1)
        )


async def test_proxy_selection_by_filters(space: SpaceHandle) -> None:
    residential = await _proxies(space, 3)
    dc = await _proxies(space, 2, group="dc")
    await space.proxies.disable(dc[0], reason="пауза", actor="test")

    assert sorted(await space.admin.proxy_selection(filters=ProxyFilters(pool="res"))) == sorted(residential)
    assert await space.admin.proxy_selection(filters=ProxyFilters(enabled=False)) == [dc[0]]
    assert len(await space.admin.proxy_selection()) == 5
    with pytest.raises(ValidationFailed, match="больше 4"):
        await space.admin.proxy_selection(limit=4)
