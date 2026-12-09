"""LH0.2: дефекты 2–4 текущего `SHARED` — гонки на реальных транзакциях PostgreSQL.

План `docs/plan/LEASE-HOLDERS-PLAN.md`, раздел 2. `MemoryStore` сериализует транзакции (`D-124`),
поэтому эти сценарии существуют только здесь. Дефекты 2 и 3 исправлены в `LH2.1` (`D-357`),
дефект 4 — в `LH1.3` (`D-360`).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_hub.crypto import associated_data
from identity_hub.enums import Lifecycle
from identity_hub.errors import RevisionConflict
from identity_hub.hub import IdentityHub, SpaceHandle
from identity_hub.lease import Lease
from tests.fixtures.api import register
from tests.fixtures.services import FAKE_TG, TgSession

pytestmark = pytest.mark.pg

MANY_HOLDERS = replace(FAKE_TG, name="fake_many", max_holders=None, session_slots={"extra": TgSession})


async def _account(hub: IdentityHub, name: str) -> tuple[SpaceHandle, UUID]:
    hub.register_service(MANY_HOLDERS)
    await hub.start()  # строка сервиса в БД
    space = hub.space(name, create=True)
    reg = await register(
        space,
        service=MANY_HOLDERS,
        external_ref="box",
        session={"auth_key": "s0"},
        lifecycle=Lifecycle.READY,
    )
    return space, reg.identity_id


async def _wait_blocked(sessionmaker: async_sessionmaker[AsyncSession], task: asyncio.Task[object]) -> None:
    blocked = text("SELECT count(*) FROM pg_locks WHERE NOT granted")
    async with sessionmaker() as session:
        for _ in range(500):
            assert not task.done(), "вторая запись не дождалась первой"
            if (await session.execute(blocked)).scalar_one():
                return
            await asyncio.sleep(0.01)
    pytest.fail("вторая запись не встала на блокировку")


async def _write_while_neighbour_holds_slot(
    space: SpaceHandle,
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    winner: Lease,
    loser: Lease,
    slot: str,
    expected_revision: int,
) -> None:
    """Первый держатель записал слот и ещё не зафиксировал; второй пишет с прочитанной ревизией."""
    aad = associated_data("ih_sessions", winner.identity_id, slot)
    envelope = space.hub._envelope
    held, go = asyncio.Event(), asyncio.Event()

    async def first() -> None:
        async with space._tx(own=True) as tx:
            payload = envelope.seal_model(TgSession(auth_key="s1"), aad)  # type: ignore[arg-type]
            assert await tx.put_session(
                winner.identity_id, slot, payload, fencing=winner.fencing, mode="in_place"
            )
            held.set()
            await go.wait()

    first_task = asyncio.create_task(first())
    await held.wait()
    second_task = asyncio.create_task(
        loser.save_session({"auth_key": "s2"}, slot, expected_revision=expected_revision)
    )
    try:
        await _wait_blocked(sessionmaker, second_task)
    finally:
        go.set()
        await first_task
    await second_task


async def test_conditional_session_write_is_compared_under_the_slot_lock(
    hub: IdentityHub, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Дефект 2 (`LH-I6`, `LH-R10`): из двух записей с одной прочитанной ревизии проходит одна."""
    space, _ = await _account(hub, "lh-defect-2")
    pool = space.pools.define("mail", service=MANY_HOLDERS)
    first, second = await pool.acquire(), await pool.acquire()
    read_revision = await second.session_revision()

    with pytest.raises(RevisionConflict):
        await _write_while_neighbour_holds_slot(
            space,
            sessionmaker,
            winner=first,
            loser=second,
            slot="default",
            expected_revision=read_revision,
        )


async def test_create_only_session_write_does_not_overwrite_a_concurrent_insert(
    hub: IdentityHub, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Дефект 3 (`LH-R11`): `expected_revision=0` — «создать, если записи нет», а не перезапись."""
    space, _ = await _account(hub, "lh-defect-3")
    pool = space.pools.define("mail", service=MANY_HOLDERS)
    first, second = await pool.acquire(), await pool.acquire()
    assert await second.session_revision("extra") == 0

    with pytest.raises(RevisionConflict):
        await _write_while_neighbour_holds_slot(
            space, sessionmaker, winner=first, loser=second, slot="extra", expected_revision=0
        )


async def test_acquire_waits_for_the_account_row_instead_of_skipping_it(
    hub: IdentityHub, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Дефект 4 (`D-360`, `LH-R02`): место есть, строка аккаунта на мгновение занята соседним захватом."""
    space, identity_id = await _account(hub, "lh-defect-4")
    pool = space.pools.define("mail", service=MANY_HOLDERS)

    async with sessionmaker() as neighbour:
        await neighbour.execute(
            text("SELECT id FROM ih_identities WHERE id = :id FOR UPDATE"), {"id": identity_id}
        )
        acquiring = asyncio.create_task(pool.acquire(wait=0))
        await asyncio.sleep(0.2)  # соседний захват держит строку миллисекунды; здесь — с запасом
        await neighbour.rollback()

    lease = await acquiring
    assert lease.identity_id == identity_id
    await lease.release()
