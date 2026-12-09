"""LH6.2: цена аренды при нескольких держателях — число запросов, HOT-heartbeat, остаток строк.

Детерминированная часть задачи: бюджет SQL round trips и поведение хранения. Замер времени под
нагрузкой — `tests/load/`, запускается явно на свободной машине.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub import IdentityCreate, IdentityHub, Lifecycle
from identity_hub.hub import SpaceHandle
from tests.fixtures.services import FAKE_TG

pytestmark = pytest.mark.pg

MANY = replace(FAKE_TG, name="fake_many_profile", max_holders=None)
# Профиль эксклюзивного захвата до очереди LH: 9 запросов на захват и 9 на освобождение (I6.4).
ACQUIRE_BUDGET = RELEASE_BUDGET = 9
HOLDERS, ROUNDS = 30, 10
STATS = text("SELECT n_tup_upd, n_tup_hot_upd FROM pg_stat_user_tables WHERE relid = 'ih_leases'::regclass")


async def _account(hub: IdentityHub, space: SpaceHandle, service: str) -> None:
    hub.register_service(MANY)
    await hub.start()  # строка сервиса в БД
    await space.identities.create(
        IdentityCreate(
            service=service, external_ref="box", session={"auth_key": "k"}, lifecycle=Lifecycle.READY
        ),
        actor="test",
    )


async def _profile(db: AsyncEngine, space: SpaceHandle, service: str) -> tuple[int, int]:
    pool = space.pools.define("profile", service=service)
    warm = await pool.acquire()
    await warm.release()
    statements: list[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement)

    event.listen(db.sync_engine, "before_cursor_execute", capture)
    try:
        lease = await pool.acquire()
        acquired = len(statements)
        await lease.release()
        released = len(statements) - acquired
    finally:
        event.remove(db.sync_engine, "before_cursor_execute", capture)
    return acquired, released


async def test_single_holder_round_trips_did_not_grow(
    hub: IdentityHub, db: AsyncEngine, space: SpaceHandle
) -> None:
    await _account(hub, space, "fake_tg")
    acquired, released = await _profile(db, space, "fake_tg")
    assert acquired <= ACQUIRE_BUDGET and released <= RELEASE_BUDGET, (acquired, released)


async def test_many_holders_cost_the_same_round_trips(
    hub: IdentityHub, db: AsyncEngine, space: SpaceHandle
) -> None:
    await _account(hub, space, MANY.name)
    neighbour = await space.pools.define("neighbour", service=MANY.name).acquire()  # аккаунт уже занят
    acquired, released = await _profile(db, space, MANY.name)
    assert acquired <= ACQUIRE_BUDGET and released <= RELEASE_BUDGET, (acquired, released)
    await neighbour.release()


async def _stats(db: AsyncEngine) -> tuple[int, int]:
    async with db.connect() as conn:
        await conn.execute(text("SELECT pg_stat_force_next_flush()"))
        row = (await conn.execute(STATS)).one()
    return int(row.n_tup_upd), int(row.n_tup_hot_upd)


async def test_heartbeat_of_many_holders_is_hot(
    hub: IdentityHub, db: AsyncEngine, space: SpaceHandle
) -> None:
    """Все держатели — строки одного аккаунта: новые индексы по `identity_id` HOT не ломают."""
    await _account(hub, space, MANY.name)
    pool = space.pools.define("hot", service=MANY.name, holder="w")
    leases = [await pool.acquire() for _ in range(HOLDERS)]
    await asyncio.sleep(1.1)  # статистика сессий сбрасывается не чаще раза в секунду
    before = await _stats(db)

    for _ in range(ROUNDS):
        for lease in leases:
            assert (await lease._extend()).expires_at is not None
    expected = HOLDERS * ROUNDS
    after = before
    for _ in range(40):  # ждём, пока backend-ы пула сбросят свою статистику
        await asyncio.sleep(0.5)
        after = await _stats(db)
        if after[0] - before[0] >= expected:
            break
    updates, hot = after[0] - before[0], after[1] - before[1]

    assert updates >= expected
    assert hot / updates >= 0.9, (hot, updates)
    for lease in leases:
        await lease.release()


async def test_finished_leases_leave_no_rows(hub: IdentityHub, db: AsyncEngine, space: SpaceHandle) -> None:
    """Таблица вставочно-удаляемая: после завершения аренд строк не остаётся, расти нечему."""
    await _account(hub, space, MANY.name)
    pool = space.pools.define("churn", service=MANY.name)
    for _ in range(20):
        leases = [await pool.acquire() for _ in range(5)]
        for lease in leases:
            await lease.release()

    async with db.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM ih_leases"))).scalar_one() == 0
        open_history = text("SELECT count(*) FROM ih_lease_history WHERE released_at IS NULL")
        assert (await conn.execute(open_history)).scalar_one() == 0
