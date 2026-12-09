"""LH1.3: гонки захвата при лимите держателей на реальных транзакциях (`LH-R01`–`LH-R03`).

Остальные строки матрицы раздела 8 плана `LEASE-HOLDERS-PLAN.md` добавляет `LH6.1`.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_hub.enums import Lifecycle
from identity_hub.errors import LeaseUnavailable
from identity_hub.hub import IdentityHub, SpaceHandle
from identity_hub.lease import Lease
from identity_hub.postgres.models import IdentityRecord, LeaseRecord
from identity_hub.service import Service
from tests.fixtures.api import register
from tests.fixtures.services import FAKE_TG

pytestmark = pytest.mark.pg

ACQUIRERS = 20


async def _account(hub: IdentityHub, service: Service[Any, Any]) -> tuple[SpaceHandle, UUID]:
    hub.register_service(service)
    await hub.start()  # строка сервиса в БД
    space = hub.space("lh-races", create=True)
    reg = await register(
        space, service=service, external_ref="box", session={"auth_key": "s"}, lifecycle=Lifecycle.READY
    )
    return space, reg.identity_id


async def _race(
    space: SpaceHandle, service: Service[Any, Any], *, pool_name: str = "race", pool_limit: int | None = None
) -> list[Lease[Any, Any]]:
    pool = space.pools.define(pool_name, service=service, max_holders=pool_limit)
    results = await asyncio.gather(*(pool.acquire(wait=0) for _ in range(ACQUIRERS)), return_exceptions=True)
    refused = [item for item in results if isinstance(item, BaseException)]
    assert all(isinstance(item, LeaseUnavailable) for item in refused), refused
    return [item for item in results if not isinstance(item, BaseException)]


async def _rows(sessionmaker: async_sessionmaker[AsyncSession]) -> list[Any]:
    async with sessionmaker() as session:
        return list((await session.execute(select(LeaseRecord))).scalars())


async def test_r01_exclusive_account_serves_one_acquirer(
    hub: IdentityHub, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    service = replace(FAKE_TG, name="race_one")
    space, _ = await _account(hub, service)

    (lease,) = await _race(space, service)

    (row,) = await _rows(sessionmaker)
    assert (row.lease_id, row.exclusive, row.fencing) == (lease.lease_id, True, 1)


async def test_r02_unlimited_account_serves_every_acquirer(
    hub: IdentityHub, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    service = replace(FAKE_TG, name="race_many", max_holders=None)
    space, identity_id = await _account(hub, service)

    leases = await _race(space, service)

    assert len(leases) == ACQUIRERS  # ни одного ложного отказа из-за занятой строки аккаунта (D-360)
    rows = await _rows(sessionmaker)
    assert {row.lease_id for row in rows} == {lease.lease_id for lease in leases}
    assert {(row.identity_id, row.exclusive, row.fencing) for row in rows} == {(identity_id, False, 0)}
    async with sessionmaker() as session:
        assert (await session.execute(select(IdentityRecord.fencing_seq))).scalar_one() == 0


async def test_r03_limited_account_serves_exactly_the_limit(
    hub: IdentityHub, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    service = replace(FAKE_TG, name="race_three", max_holders=3)
    space, _ = await _account(hub, service)

    leases = await _race(space, service)

    assert len(leases) == 3
    assert {row.lease_id for row in await _rows(sessionmaker)} == {lease.lease_id for lease in leases}


async def test_r04_pool_limit_serves_one_acquirer_per_pool(
    hub: IdentityHub, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    service = replace(FAKE_TG, name="race_pools", max_holders=None)
    space, _ = await _account(hub, service)

    checks, probes = await asyncio.gather(
        _race(space, service, pool_name="check", pool_limit=1),
        _race(space, service, pool_name="probe", pool_limit=1),
    )

    assert (len(checks), len(probes)) == (1, 1)  # по одному держателю на пул, пулы друг другу не мешают
    assert sorted(row.pool for row in await _rows(sessionmaker)) == ["check", "probe"]


async def _strict_group(space: SpaceHandle, proxies: int = 2) -> list[Any]:
    created = [
        await space.proxies.create(f"http://u:pw@127.0.0.1:{8600 + n}", group="g", max_identities=1)
        for n in range(proxies)
    ]
    await space.proxies.configure_group("g", capacity_accounting="allocations", actor="test", reason="enable")
    return created


async def _proxy_counters(space: SpaceHandle, proxies: list[Any]) -> list[tuple[int, int, int]]:
    from identity_hub.proxy_allocator import reconcile_counters

    async with space._tx() as tx:
        rows = [await tx.get_proxy(proxy.id) for proxy in proxies]
        for proxy in proxies:
            assert await reconcile_counters(tx, proxy.id) == []
    return sorted((row.bound_count, row.reserved_count, row.draining_count) for row in rows)


async def test_r06_concurrent_acquirers_share_one_reservation(hub: IdentityHub) -> None:
    from identity_hub import ProxyBindingPolicy, ProxyPolicy

    service = replace(FAKE_TG, name="race_proxy", max_holders=None)
    space, identity_id = await _account(hub, service)
    proxies = await _strict_group(space)
    pool = space.pools.define(
        "parse", service=service, proxy_policy=ProxyPolicy(group="g", binding=ProxyBindingPolicy())
    )

    leases = await asyncio.gather(*(pool.acquire(among=[identity_id]) for _ in range(10)))

    assert len({lease.proxy_allocation_id for lease in leases}) == 1  # одно назначение на аккаунт
    assert len({lease.proxy_id for lease in leases}) == 1
    assert await _proxy_counters(space, proxies) == [(0, 0, 0), (0, 1, 0)]  # ёмкость занята один раз
    await asyncio.gather(*(lease.release() for lease in leases))
    assert await _proxy_counters(space, proxies) == [(0, 0, 0), (0, 0, 0)]


async def test_r07_r08_owner_leaves_while_neighbours_confirm(hub: IdentityHub) -> None:
    from identity_hub import ProxyBindingPolicy, ProxyPolicy

    service = replace(FAKE_TG, name="race_confirm", max_holders=None)
    space, identity_id = await _account(hub, service)
    proxies = await _strict_group(space)
    pool = space.pools.define(
        "parse", service=service, proxy_policy=ProxyPolicy(group="g", binding=ProxyBindingPolicy())
    )
    owner = await pool.acquire(among=[identity_id])
    first, second = await pool.acquire(among=[identity_id]), await pool.acquire(among=[identity_id])

    _, one, two = await asyncio.gather(
        owner.release(),
        first.confirm_proxy(reason="first"),
        second.confirm_proxy(reason="second"),
    )

    assert one.state == two.state == "bound" and one.allocation_id == two.allocation_id
    assert await _proxy_counters(space, proxies) == [(0, 0, 0), (1, 0, 0)]  # одна привязка
    await first.release()
    await second.release()
    assert await _proxy_counters(space, proxies) == [(0, 0, 0), (1, 0, 0)]


async def _lease_events(space: SpaceHandle, lease_id: UUID) -> list[str]:
    from identity_hub.read.events import EventFilters

    page = await space.admin.event_page(filters=EventFilters(include_journal=True), limit=200)
    return sorted(
        event.type
        for event in page.items
        if event.lease_id == lease_id and event.type in {"lease.released", "lease.expired", "lease.lost"}
    )


async def test_r14_release_and_cleanup_close_the_lease_once(hub: IdentityHub) -> None:
    from datetime import timedelta

    service = replace(FAKE_TG, name="race_cleanup", max_holders=None)
    space, identity_id = await _account(hub, service)
    pool = space.pools.define(
        "short",
        service=service,
        ttl=timedelta(seconds=0.3),
        heartbeat=timedelta(seconds=0.1),
        safety_margin=timedelta(seconds=0.1),
    )
    for _ in range(5):
        lease = await pool.acquire(among=[identity_id])
        await asyncio.sleep(0.4)  # срок вышел: release и фоновая уборка закрывают одну и ту же аренду

        await asyncio.gather(lease.release(), hub.maintenance.run_all())

        (history,) = [
            row for row in await space.admin.lease_history(identity_id) if row.lease_id == lease.lease_id
        ]
        assert history.released_at is not None and history.end_reason == "expired"
        assert await _lease_events(space, lease.lease_id) == ["lease.expired"]  # одно событие
        async with space._tx(own=True) as tx:
            assert await tx.live_leases(identity_id) == []


async def test_r15_heartbeat_does_not_revive_a_revoked_lease(
    hub: IdentityHub, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    from identity_hub.store.base import LeaseCounters

    service = replace(FAKE_TG, name="race_revoke", max_holders=None)
    space, identity_id = await _account(hub, service)
    pool = space.pools.define("parse", service=service)
    for _ in range(10):
        victim, neighbour = await pool.acquire(among=[identity_id]), await pool.acquire(among=[identity_id])

        await asyncio.gather(
            hub._store.renew_leases([victim._row.token, neighbour._row.token], 60.0),
            space.pools.revoke_lease(victim.lease_id, actor="ops", reason="race"),
        )

        assert {row.lease_id for row in await _rows(sessionmaker)} == {neighbour.lease_id}
        async with space._tx(own=True) as tx:
            assert (await tx.extend_lease(victim._row, 60.0, LeaseCounters.empty())).expires_at is None
            assert (await tx.extend_lease(neighbour._row, 60.0, LeaseCounters.empty())).expires_at is not None
        await neighbour.release()


async def test_r16_concurrent_acquires_with_one_key_get_one_lease(
    hub: IdentityHub, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    service = replace(FAKE_TG, name="race_key", max_holders=None)
    space, identity_id = await _account(hub, service)
    pool = space.pools.define("parse", service=service, holder="worker-1")

    leases = await asyncio.gather(
        *(pool.acquire(among=[identity_id], idempotency_key="job:1") for _ in range(8))
    )

    assert len({lease.lease_id for lease in leases}) == 1  # повтор ключа — та же аренда
    assert [row.lease_id for row in await _rows(sessionmaker)] == [leases[0].lease_id]
    other = await pool.acquire(among=[identity_id], idempotency_key="job:2")
    assert other.lease_id != leases[0].lease_id
