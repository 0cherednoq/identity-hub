"""Гонки записи объявленных документов и транзакция вызывающего."""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_hub import SpaceHandle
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
