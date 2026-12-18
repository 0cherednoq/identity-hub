"""Гонки записи объявленных документов и транзакция вызывающего."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_hub import ConcurrentModification, LeaseLost, LeaseOwnershipLost, SpaceHandle
from identity_hub.postgres.models import LeaseRecord
from tests.fixtures.data_journal import COINS, NAMESPACE, Wallet, create_wallet

pytestmark = pytest.mark.pg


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
