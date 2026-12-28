"""Гонки записи объявленных документов и транзакция вызывающего."""

import asyncio
from collections.abc import Awaitable
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_hub import (
    ConcurrentModification,
    IdentityCreate,
    LeaseLost,
    LeaseOwnershipLost,
    NotFound,
    SpaceHandle,
)
from identity_hub.postgres.models import FieldChangeRecord, LeaseRecord
from tests.fixtures.data_journal import COINS, NAMESPACE, Wallet, create_wallet
from tests.fixtures.field_history import LEDGER, register_ledger

pytestmark = pytest.mark.pg


async def _wallet_account(space: SpaceHandle, ref: str) -> UUID:
    """Ещё один аккаунт сервиса кошелька; сам сервис регистрирует `create_wallet`."""
    identity = await space.identities.create(
        IdentityCreate(service="wallet", external_ref=ref, lifecycle="ready", sessions={"default": {}}),
        actor="test",
    )
    return identity.id


async def _journal(sessionmaker: async_sessionmaker[AsyncSession], identity_id: UUID) -> tuple[int, int]:
    """Число текстовых и числовых строк журнала аккаунта, в том числе удалённого."""
    change = FieldChangeRecord
    async with sessionmaker() as session:
        rows = (
            await session.execute(
                select(change.new_text.is_not(None) | change.old_text.is_not(None)).where(
                    change.identity_id == identity_id
                )
            )
        ).scalars()
        texts = list(rows)
    return sum(texts), len(texts) - sum(texts)


async def _deleted(space: SpaceHandle, identity_id: UUID) -> bool:
    try:
        await space.identities.get(identity_id)
    except NotFound:
        return True
    return False


async def test_patch_in_user_transaction(
    space: SpaceHandle,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    identity_id = await create_wallet(space)
    async with sessionmaker() as user:
        await user.begin()
        bound = space.using(user)
        await bound.data.patch(identity_id, NAMESPACE, {"coins": 1}, actor="test")
        async with bound._tx() as tx:
            assert len(await tx.list_field_changes(identity_id, COINS)) == 1
        await user.rollback()
    assert await space.data.load(identity_id, NAMESPACE, Wallet) is None
    async with space._tx() as tx:
        assert await tx.list_field_changes(identity_id, COINS) == []


async def test_increment_key_in_user_transaction(
    space: SpaceHandle,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    identity_id = await create_wallet(space)
    async with sessionmaker() as user:
        await user.begin()
        await space.using(user).data.increment(
            identity_id,
            NAMESPACE,
            {"coins": 3},
            actor="worker",
            idempotency_key="rollback",
        )
        await user.rollback()
    # Ключ откатывается вместе с документом и журналом, повтор действительно прибавляет.
    assert (
        await space.data.increment(
            identity_id,
            NAMESPACE,
            {"coins": 3},
            actor="worker",
            idempotency_key="rollback",
        )
        == 1
    )
    record = await space.data.load(identity_id, NAMESPACE, Wallet)
    assert record is not None and record.value.coins == 3
    async with space._tx() as tx:
        assert [r.new_num for r in await tx.list_field_changes(identity_id, COINS)] == [3, 0]


async def test_cf_r04_parallel_patches(space: SpaceHandle) -> None:
    identity_id = await create_wallet(space)
    async with asyncio.timeout(8):
        await asyncio.gather(
            space.data.patch(identity_id, NAMESPACE, {"coins": 3}, actor="first"),
            space.data.patch(identity_id, NAMESPACE, {"balance": "1.25"}, actor="second"),
        )
    record = await space.data.load(identity_id, NAMESPACE, Wallet)
    assert record is not None and record.version == 2
    assert record.value.coins == 3 and record.value.balance == 1.25


@pytest.mark.parametrize("existing", [True, False], ids=["CF-R01", "CF-R02"])
async def test_parallel_increments(space: SpaceHandle, existing: bool) -> None:
    identity_id = await create_wallet(space)
    if existing:
        await space.data.save(identity_id, NAMESPACE, Wallet(coins=0), expected_version=None)
    async with asyncio.timeout(8):
        await asyncio.gather(
            *(space.data.increment(identity_id, NAMESPACE, {"coins": 1}, actor="worker") for _ in range(20))
        )
    record = await space.data.load(identity_id, NAMESPACE, Wallet)
    assert record is not None and record.value.coins == 20 and record.version == 20 + existing
    async with space._tx() as tx:
        rows = await tx.list_field_changes(identity_id, COINS)
        assert [row.kind for row in rows] == ["change"] * 20 + ["initial"]
        assert [row.new_num for row in rows] == list(range(20, -1, -1))
        assert [row.delta for row in rows[:-1]] == [1] * 20


async def test_cf_r03_stale_save(space: SpaceHandle, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    identity_id = await create_wallet(space)
    await space.data.save(identity_id, NAMESPACE, Wallet(coins=1), expected_version=None)
    async with asyncio.timeout(8), sessionmaker() as user:
        await user.begin()
        await space.using(user).data.increment(identity_id, NAMESPACE, {"coins": 1}, actor="worker")
        stale = asyncio.create_task(
            space.data.save(identity_id, NAMESPACE, Wallet(coins=100), expected_version=1)
        )
        await asyncio.sleep(0.05)
        await user.commit()
        with pytest.raises(ConcurrentModification):
            await stale
    record = await space.data.load(identity_id, NAMESPACE, Wallet)
    assert record is not None and record.value.coins == 2


async def test_cf_r07_duplicate_increment(space: SpaceHandle) -> None:
    identity_id = await create_wallet(space)
    async with asyncio.timeout(8):
        versions = await asyncio.gather(
            *(
                space.data.increment(
                    identity_id, NAMESPACE, {"coins": 3}, actor="worker", idempotency_key="same"
                )
                for _ in range(2)
            )
        )
    assert versions == [1, 1]
    record = await space.data.load(identity_id, NAMESPACE, Wallet)
    assert record is not None and record.value.coins == 3
    async with space._tx() as tx:
        assert [row.kind for row in await tx.list_field_changes(identity_id, COINS)] == ["change", "initial"]


async def test_cf_r05_increment_and_revoke(space: SpaceHandle) -> None:
    identity_id = await create_wallet(space)
    await space.data.save(identity_id, NAMESPACE, Wallet(coins=1), expected_version=None)
    lease = await space.pools.define("work", service="wallet", max_holders=3).acquire()
    async with asyncio.timeout(8):
        written, revoked = await asyncio.gather(
            lease.data.increment(NAMESPACE, {"coins": 2}),
            space.pools.revoke(identity_id, actor="admin", reason="остановка"),
            return_exceptions=True,
        )
    assert revoked is True
    assert written == 2 or isinstance(written, LeaseLost)
    record = await space.data.load(identity_id, NAMESPACE, Wallet)
    assert record is not None
    async with space._tx() as tx:
        rows = await tx.list_field_changes(identity_id, COINS)
    if written == 2:
        assert record.value.coins == 3 and record.version == 2
        assert rows[0].lease_id == lease.lease_id and len(rows) == 2
    else:
        assert record.value.coins == 1 and record.version == 1 and len(rows) == 1


async def test_lease_expires_while_waiting_for_identity(
    space: SpaceHandle,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    identity_id = await create_wallet(space)
    lease = await space.pools.define("work", service="wallet", max_holders=3).acquire()
    async with asyncio.timeout(8), sessionmaker() as user:
        await user.begin()
        async with space.using(user)._tx() as tx:
            await tx.lock_identities([identity_id])
        await user.execute(
            update(LeaseRecord)
            .where(LeaseRecord.lease_id == lease.lease_id)
            .values(expires_at=func.clock_timestamp() + timedelta(milliseconds=300))
        )
        pending = asyncio.create_task(lease.data.increment(NAMESPACE, {"coins": 1}))
        await asyncio.sleep(0.4)
        await user.commit()
        with pytest.raises(LeaseOwnershipLost):
            await pending
    assert await space.data.load(identity_id, NAMESPACE, Wallet) is None


async def test_cf_r06_delete_waits_for_write(
    space: SpaceHandle, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Удаление ждёт запись и убирает текст, который она успела записать."""
    identity_id = await create_wallet(space)
    async with asyncio.timeout(8), sessionmaker() as user:
        await user.begin()
        await space.using(user).data.patch(
            identity_id, NAMESPACE, {"coins": 5, "details": {"label": "личное"}}, actor="worker"
        )
        deleting = asyncio.create_task(space.identities.delete(identity_id, actor="admin"))
        await asyncio.sleep(0.1)
        assert not deleting.done()  # ждёт блокировку аккаунта
        await user.commit()
        await deleting
    assert await _deleted(space, identity_id)
    assert await _journal(sessionmaker, identity_id) == (0, 1)  # числовая история пережила удаление


async def test_cf_r06_write_waits_for_delete(
    space: SpaceHandle, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Запись, дождавшаяся удаления, получает `NotFound` и ничего не пишет."""
    identity_id = await create_wallet(space)
    async with asyncio.timeout(8), sessionmaker() as user:
        await user.begin()
        await space.using(user).identities.delete(identity_id, actor="admin")
        writing = asyncio.create_task(
            space.data.patch(identity_id, NAMESPACE, {"details": {"label": "поздно"}}, actor="worker")
        )
        await asyncio.sleep(0.1)
        assert not writing.done()
        await user.commit()
        with pytest.raises(NotFound):
            await writing
    assert await _journal(sessionmaker, identity_id) == (0, 0)


async def test_cf_r06_parallel_writes_and_delete(
    space: SpaceHandle, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Данные, профиль и аренда пишут одновременно с удалением: нет deadlock и текста удалённых."""
    first = await create_wallet(space)
    await register_ledger(space.hub)
    wallets = [first, *[await _wallet_account(space, f"r06-{index}") for index in range(5)]]
    ledgers = [
        (
            await space.identities.create(
                IdentityCreate(service=LEDGER, external_ref=f"r06-{index}", profile={"nickname": "n"}),
                actor="test",
            )
        ).id
        for index in range(6)
    ]
    lease = await space.pools.define("work", service="wallet", max_holders=3).acquire()
    leased = lease.identity_id

    def writers(index: int) -> list[Awaitable[object]]:
        wallet, ledger = wallets[index], ledgers[index]
        calls: list[Awaitable[object]] = [
            space.data.patch(wallet, NAMESPACE, {"details": {"label": f"имя {n}"}}, actor="w")
            for n in range(3)
        ]
        calls += [space.data.increment(wallet, NAMESPACE, {"coins": 1}, actor="w") for _ in range(3)]
        calls += [
            space.identities.update(ledger, profile={"nickname": f"ник {n}"}, actor="w") for n in range(3)
        ]
        if wallet == leased:
            calls += [lease.data.patch(NAMESPACE, {"details": {"label": f"аренда {n}"}}) for n in range(3)]
        return calls

    outcomes: list[str] = []
    async with asyncio.timeout(9):
        for index in range(len(wallets)):
            calls = writers(index)
            # Удаление встаёт в разные места очереди, чтобы порядок блокировок менялся от раунда к раунду.
            middle = index * len(calls) // (len(wallets) - 1)
            calls.insert(middle, space.identities.delete(wallets[index], actor="admin", revoke=True))
            calls.insert(middle, space.identities.delete(ledgers[index], actor="admin"))
            results = await asyncio.gather(*calls, return_exceptions=True)
            errors = [r for r in results if isinstance(r, BaseException)]
            unexpected = [r for r in errors if not isinstance(r, NotFound | LeaseLost)]
            assert unexpected == [], unexpected
            outcomes += ["lost" if isinstance(r, BaseException) else "written" for r in results]
    # Удаление действительно шло вперемешку с записями: часть успела, часть опоздала.
    assert {"lost", "written"} <= set(outcomes)
    for identity_id in (*wallets, *ledgers):
        assert await _deleted(space, identity_id)
    async with sessionmaker() as session:
        fields = (
            await session.execute(
                select(FieldChangeRecord.field).where(FieldChangeRecord.identity_id.in_([*wallets, *ledgers]))
            )
        ).scalars()
        # Числовая история кошельков пережила удаление, строк ника и метки нет ни одной.
        assert set(fields) == {COINS}
    for identity_id in (*wallets, *ledgers):
        assert (await _journal(sessionmaker, identity_id))[0] == 0, identity_id


async def test_cf_r08_init_history_during_writes(
    space: SpaceHandle, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """`init-history` и прибавки вперемешку: одна строка `initial` на поле и CF-I4."""
    first = await create_wallet(space)
    ids = [first, *[await _wallet_account(space, f"r08-{index}") for index in range(7)]]
    for index, identity_id in enumerate(ids):
        await space.data.save(identity_id, NAMESPACE, Wallet(coins=10 + index), expected_version=None)
    async with sessionmaker.begin() as session:  # история включена после того, как значения появились
        await session.execute(delete(FieldChangeRecord))

    increments = [
        space.data.increment(identity_id, NAMESPACE, {"coins": 1}, actor="worker")
        for _ in range(3)
        for identity_id in ids
    ]
    # Два запуска с разными пачками встают между прибавками в разных местах.
    calls: list[Awaitable[int]] = list(increments)
    calls.insert(4, space.fields.init_history("wallet", batch_size=2))
    calls.insert(12, space.fields.init_history("wallet", batch_size=3))
    async with asyncio.timeout(8):
        await asyncio.gather(*calls)

    for index, identity_id in enumerate(ids):
        record = await space.data.load(identity_id, NAMESPACE, Wallet)
        assert record is not None and record.value.coins == 13 + index
        async with space._tx() as tx:
            rows = list(reversed(await tx.list_field_changes(identity_id, COINS)))
        kinds = [row.kind for row in rows]
        assert kinds == ["initial", "change", "change", "change"], (identity_id, kinds)
        assert rows[0].new_num is not None
        total = rows[0].new_num + sum((row.delta or Decimal(0)) for row in rows[1:])
        assert total == record.value.coins  # CF-I4
