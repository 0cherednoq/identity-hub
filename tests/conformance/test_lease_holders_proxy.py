"""LH4.2–LH4.3: назначение прокси при нескольких арендах аккаунта (`D-359`, план, раздел 6).

Инвариант `LH-I8`: у аккаунта не больше одного незавершённого назначения. Следующая аренда
присоединяется к существующему, владение резервом переходит к живой аренде.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from tests.fixtures.api import register
from tests.fixtures.services import FAKE_TG

from identity_hub import (
    IdentityHub,
    LeaseUnavailable,
    ProxyAssignmentConflict,
    ProxyBindingPolicy,
    ProxyPolicy,
    RegionIn,
    SpaceHandle,
)
from identity_hub.clock import FakeClock
from identity_hub.pool import Pool
from identity_hub.proxy_allocator import reconcile_counters

pytestmark = pytest.mark.conformance

MANY = replace(FAKE_TG, name="fake_many_proxy", max_holders=None)


async def _setup(
    hub: IdentityHub, space: SpaceHandle, *, proxies: int = 2, accounts: int = 1
) -> tuple[list[Any], list[UUID]]:
    hub.register_service(MANY)
    await hub.start()  # строка сервиса в БД
    created = [
        await space.proxies.create(f"http://u:pw@127.0.0.1:{8700 + n}", group="g", max_identities=1)
        for n in range(proxies)
    ]
    await space.proxies.configure_group("g", capacity_accounting="allocations", actor="test", reason="enable")
    ids = [
        (
            await register(
                space,
                service=MANY.name,
                external_ref=f"box-{n}",
                lifecycle="ready",
                session={"auth_key": "k"},
            )
        ).identity_id
        for n in range(accounts)
    ]
    return created, ids


def _pool(space: SpaceHandle, name: str = "parse", **options: Any) -> Pool[Any, Any]:
    return space.pools.define(
        name,
        service=MANY.name,
        proxy_policy=ProxyPolicy(group="g", binding=options.pop("binding", ProxyBindingPolicy())),
        **options,
    )


async def _counters(space: SpaceHandle, proxies: list[Any]) -> list[tuple[int, int, int]]:
    async with space._tx() as tx:
        rows = [await tx.get_proxy(proxy.id) for proxy in proxies]
        for proxy in proxies:  # сверка не находит расхождений
            assert await reconcile_counters(tx, proxy.id) == []
    return [(row.bound_count, row.reserved_count, row.draining_count) for row in rows]


async def _allocation(space: SpaceHandle, allocation_id: UUID | None) -> Any:
    assert allocation_id is not None
    async with space._tx() as tx:
        return await tx.proxy_allocation(allocation_id)


async def test_second_lease_joins_the_reservation(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    """`LH-R06`: одно назначение, один прокси, ёмкость занята один раз."""
    proxies, (identity,) = await _setup(hub_under_test, space)
    pool = _pool(space)

    first = await pool.acquire(among=[identity])
    second = await pool.acquire(among=[identity])
    third = await _pool(space, "check", max_holders=1).acquire(among=[identity])

    assert first.proxy_allocation_id is not None
    assert first.proxy_allocation_id == second.proxy_allocation_id == third.proxy_allocation_id
    assert first.proxy_id == second.proxy_id == third.proxy_id
    row = await _allocation(space, first.proxy_allocation_id)
    assert (row.state, row.owner_lease_id) == ("reserved", first.lease_id)
    assert sorted(await _counters(space, proxies)) == [(0, 0, 0), (0, 1, 0)]
    for lease in (first, second, third):
        await lease.release()
    assert await _counters(space, proxies) == [(0, 0, 0), (0, 0, 0)]


async def test_ownership_passes_to_a_live_neighbour(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    """`LH-R07`: владелец резерва завершается, сосед жив — резерв не освобождён, владение передано."""
    proxies, (identity,) = await _setup(hub_under_test, space)
    pool = _pool(space)
    owner = await pool.acquire(among=[identity])
    neighbour = await pool.acquire(among=[identity])
    newest = await pool.acquire(among=[identity])

    await owner.release()

    row = await _allocation(space, neighbour.proxy_allocation_id)
    assert (row.state, row.owner_lease_id) == ("reserved", neighbour.lease_id)  # старейшая из живых
    assert sorted(await _counters(space, proxies)) == [(0, 0, 0), (0, 1, 0)]
    assert (await neighbour.confirm_proxy(reason="accepted")).state == "bound"
    assert sorted(await _counters(space, proxies)) == [(0, 0, 0), (1, 0, 0)]
    await neighbour.release()
    await newest.release()
    assert sorted(await _counters(space, proxies)) == [(0, 0, 0), (1, 0, 0)]  # привязка остаётся


async def test_any_attached_lease_can_confirm(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    """`LH-R08` без гонки: подтверждает не владелец, владелец получает тот же результат."""
    proxies, (identity,) = await _setup(hub_under_test, space)
    pool = _pool(space)
    owner = await pool.acquire(among=[identity])
    joined = await pool.acquire(among=[identity])

    confirmed = await joined.confirm_proxy(reason="joined accepted")
    repeated = await owner.confirm_proxy(reason="owner repeats")

    assert confirmed.state == "bound" and repeated == confirmed
    assert sorted(await _counters(space, proxies)) == [(0, 0, 0), (1, 0, 0)]
    late = await pool.acquire(among=[identity])  # к привязанному назначению тоже присоединяются
    assert late.proxy_allocation_id == confirmed.allocation_id
    for lease in (owner, joined, late):
        await lease.release()
    assert sorted(await _counters(space, proxies)) == [(0, 0, 0), (1, 0, 0)]


async def test_last_holder_expiry_releases_the_reservation(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """`LH-R09`, `LH-R12`: брошенные аренды закрывает уборка, резерв освобождён, счётчики сходятся."""
    proxies, (identity,) = await _setup(hub_under_test, space)
    short = {
        "ttl": timedelta(seconds=0.3),
        "heartbeat": timedelta(seconds=0.1),
        "safety_margin": timedelta(seconds=0.1),
    }
    pool = _pool(space, **short)
    first = await pool.acquire(among=[identity])
    second = await pool.acquire(among=[identity])
    allocation_id = first.proxy_allocation_id
    assert second.proxy_allocation_id == allocation_id

    if isinstance(hub_under_test.clock, FakeClock):
        hub_under_test.clock.advance(1)
    else:
        await asyncio.sleep(0.6)
    report = await hub_under_test.maintenance.run_all()

    assert report.counts["leases"] == 2
    assert (await _allocation(space, allocation_id)).state == "released"
    assert await _counters(space, proxies) == [(0, 0, 0), (0, 0, 0)]


async def test_expired_owner_hands_the_reservation_over(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """Владелец резерва упал, сосед жив: уборка закрывает владельца и передаёт владение."""
    proxies, (identity,) = await _setup(hub_under_test, space)
    owner = await _pool(
        space,
        "short",
        ttl=timedelta(seconds=0.3),
        heartbeat=timedelta(seconds=0.1),
        safety_margin=timedelta(seconds=0.1),
    ).acquire(among=[identity])
    neighbour = await _pool(space).acquire(among=[identity])

    if isinstance(hub_under_test.clock, FakeClock):
        hub_under_test.clock.advance(1)
    else:
        await asyncio.sleep(0.6)
    report = await hub_under_test.maintenance.run_all()

    assert report.counts["leases"] == 1
    row = await _allocation(space, owner.proxy_allocation_id)
    assert (row.state, row.owner_lease_id) == ("reserved", neighbour.lease_id)
    assert (await neighbour.confirm_proxy(reason="accepted")).state == "bound"
    await neighbour.release()
    assert sorted(await _counters(space, proxies)) == [(0, 0, 0), (1, 0, 0)]


async def test_reservation_capacity_is_per_account(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    """Присоединение не обходит ёмкость: чужому аккаунту прокси с занятым местом не выдаётся."""
    proxies, (first_account, second_account) = await _setup(hub_under_test, space, proxies=1, accounts=2)
    pool = _pool(space)
    holders = [await pool.acquire(among=[first_account]) for _ in range(2)]

    with pytest.raises(LeaseUnavailable):
        await pool.acquire(among=[second_account])

    for lease in holders:
        await lease.release()
    other = await pool.acquire(among=[second_account])  # место освободилось с последним держателем
    assert await _counters(space, proxies) == [(0, 1, 0)]
    await other.release()


async def test_joining_with_another_policy_is_a_conflict(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    proxies, (identity,) = await _setup(hub_under_test, space)
    first = await _pool(space).acquire(among=[identity])
    strict = _pool(
        space, "strict", binding=ProxyBindingPolicy(bind_when=RegionIn("standing", states={"good"}))
    )

    with pytest.raises(ProxyAssignmentConflict):
        await strict.acquire(among=[identity])

    assert sorted(await _counters(space, proxies)) == [(0, 0, 0), (0, 1, 0)]
    await first.release()


async def test_deleting_an_account_revokes_every_holder_and_frees_the_proxy(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """Удаление с `revoke=True` при нескольких арендах закрывает общее назначение с последней из них."""
    proxies, (identity,) = await _setup(hub_under_test, space)
    pool = _pool(space)
    first, second = await pool.acquire(among=[identity]), await pool.acquire(among=[identity])
    allocation_id = first.proxy_allocation_id
    assert second.proxy_allocation_id == allocation_id

    await space.identities.delete(identity, actor="ops", revoke=True)

    async with space._tx() as tx:
        assert await tx.get_identity(identity) is None
        assert await tx.proxy_allocations(identity_id=identity) == []
    assert await _counters(space, proxies) == [(0, 0, 0), (0, 0, 0)]
    history = await space.admin.lease_history(identity)
    assert sorted(row.lease_id for row in history) == sorted([first.lease_id, second.lease_id])
    assert {row.end_reason for row in history} == {"revoked"}
