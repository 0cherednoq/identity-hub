"""Запись объявленных документов и атомарность истории на обоих хранилищах."""

from uuid import UUID

import pytest
from tests.fixtures.data_journal import BALANCE, COINS, NAMESPACE, Details, Wallet, create_wallet

from identity_hub import ConcurrentModification, SpaceHandle, ValidationFailed

pytestmark = pytest.mark.conformance


@pytest.fixture
async def wallet_id(space: SpaceHandle) -> UUID:
    return await create_wallet(space)


async def test_save_and_patch_history(space: SpaceHandle, wallet_id: UUID) -> None:
    assert (
        await space.data.save(
            wallet_id,
            NAMESPACE,
            Wallet(details=Details(level=2)),
            expected_version=None,
        )
        == 1
    )
    async with space._tx() as tx:
        assert await tx.list_field_changes(wallet_id, COINS) == []
        assert await tx.list_field_changes(wallet_id, BALANCE) == []
        level = await tx.list_field_changes(wallet_id, "data.farm.wallet.details.level")
        assert len(level) == 1 and level[0].kind == "initial" and level[0].new_num == 2

    assert (
        await space.data.patch(
            wallet_id,
            NAMESPACE,
            {"coins": 1000, "details": {"label": "new"}},
            actor="sync",
        )
        == 2
    )
    assert (
        await space.data.patch(
            wallet_id,
            NAMESPACE,
            {"coins": 900, "optional": 1, "count": 3},
            actor="op",
            correction=True,
            reason="сверка",
            expected_version=2,
        )
        == 3
    )
    await space.data.patch(wallet_id, NAMESPACE, {"optional": None, "coins": 900}, actor="sync")
    result = await space.data.load(wallet_id, NAMESPACE, Wallet)
    assert result is not None
    assert (result.schema_version, result.version) == (2, 4)
    assert result.value.details == Details(level=2, label="new")
    assert result.value.binary == result.value.encoded == b"\x00\xff"
    assert result.value.coins == 900
    async with space._tx() as tx:
        rows = await tx.list_field_changes(wallet_id, COINS)
        assert [(r.kind, r.new_num, r.delta) for r in rows] == [
            ("correction", 900, -100),
            ("initial", 1000, None),
        ]
        assert rows[0].actor == "op" and rows[0].reason == "сверка"
        assert [r.kind for r in await tx.list_field_changes(wallet_id, "data.farm.wallet.optional")] == [
            "removed",
            "initial",
        ]
        assert (
            await tx.fields_with_history(
                wallet_id,
                [
                    "data.farm.wallet.secret",
                    "data.farm.wallet.secret_bytes",
                    "data.farm.wallet.count",
                ],
            )
            == set()
        )
    with pytest.raises(ConcurrentModification):
        await space.data.patch(wallet_id, NAMESPACE, {"coins": 1}, actor="test", expected_version=1)
    with pytest.raises(ValidationFailed):
        await space.data.patch(wallet_id, NAMESPACE, {"coins": -1}, actor="test")
    with pytest.raises(ValidationFailed):
        await space.data.patch(wallet_id, NAMESPACE, {"unknown": 1}, actor="test")
    with pytest.raises(ValidationFailed):
        await space.data.patch(wallet_id, "legacy", {"coins": 1}, actor="test")
    assert await space.data.load(wallet_id, NAMESPACE, Wallet) == result


async def test_patch_rollback(space: SpaceHandle, wallet_id: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    await space.data.patch(wallet_id, NAMESPACE, {"coins": 3}, actor="test")
    async with space._tx() as tx:
        original = type(tx).insert_field_changes
        tx_type = type(tx)

    async def fail_after_insert(self, identity_id, service, changes):
        await original(self, identity_id, service, changes)
        raise RuntimeError("сбой журнала")

    with monkeypatch.context() as patch:
        patch.setattr(tx_type, "insert_field_changes", fail_after_insert)
        with pytest.raises(RuntimeError, match="сбой журнала"):
            await space.data.patch(wallet_id, NAMESPACE, {"coins": 4}, actor="test")
    result = await space.data.load(wallet_id, NAMESPACE, Wallet)
    assert result is not None and result.version == 1 and result.value.coins == 3
    async with space._tx() as tx:
        assert [r.new_num for r in await tx.list_field_changes(wallet_id, COINS)] == [3]
