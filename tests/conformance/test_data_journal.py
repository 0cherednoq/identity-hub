"""Запись объявленных документов и атомарность истории на обоих хранилищах."""

from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import SecretBytes, SecretStr
from sqlalchemy import func, update
from tests.fixtures.data_journal import BALANCE, COINS, NAMESPACE, Details, Wallet, create_wallet

from identity_hub import (
    ConcurrentModification,
    IdempotencyConflict,
    LeaseLost,
    LeaseOwnershipLost,
    SpaceHandle,
    ValidationFailed,
)
from identity_hub.clock import FakeClock
from identity_hub.postgres.models import LeaseRecord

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


async def test_increment_multiple_fields(space: SpaceHandle, wallet_id: UUID) -> None:
    version = await space.data.increment(
        wallet_id,
        NAMESPACE,
        {"coins": 5, "balance": Decimal("0.025"), "details.level": 1, "count": 3},
        actor="worker",
        idempotency_key="one",
    )
    assert version == 1
    assert (
        await space.data.increment(
            wallet_id,
            NAMESPACE,
            {"coins": Decimal("5.0"), "balance": Decimal("0.0250"), "details.level": 1, "count": 3},
            actor="worker",
            idempotency_key="one",
        )
        == version
    )
    with pytest.raises(IdempotencyConflict):
        await space.data.increment(wallet_id, NAMESPACE, {"coins": 7}, actor="worker", idempotency_key="one")
    await space.data.increment(
        wallet_id, NAMESPACE, {"coins": -2, "balance": Decimal("-0.005")}, actor="worker"
    )
    record = await space.data.load(wallet_id, NAMESPACE, Wallet)
    assert record is not None and record.version == 2
    assert record.value.coins == 3 and record.value.balance == Decimal("0.020")
    assert record.value.details == Details(level=1, label="default") and record.value.count == 3
    async with space._tx() as tx:
        for field, baseline, deltas in (
            (COINS, 0, [-2, 5]),
            (BALANCE, Decimal("0"), [Decimal("-0.005"), Decimal("0.025")]),
        ):
            rows = await tx.list_field_changes(wallet_id, field)
            assert [row.kind for row in rows] == ["change", "change", "initial"]
            assert [row.delta for row in rows[:-1]] == deltas
            assert rows[-1].new_num == baseline
    for invalid in (
        {"coins": -4, "balance": 1},
        {"coins": Decimal("0.1")},
        {"optional": 1},
        {"details.label": 1},
        {"unknown": 1},
    ):
        with pytest.raises(ValidationFailed):
            await space.data.increment(wallet_id, NAMESPACE, invalid, actor="worker", idempotency_key="retry")
        assert await space.data.load(wallet_id, NAMESPACE, Wallet) == record
    assert (
        await space.data.increment(
            wallet_id, NAMESPACE, {"coins": -3}, actor="worker", idempotency_key="retry"
        )
        == 3
    )


async def test_increment_baseline_existing_document(space: SpaceHandle, wallet_id: UUID) -> None:
    await space.data.save(wallet_id, NAMESPACE, Wallet(), expected_version=None)
    await space.data.increment(wallet_id, NAMESPACE, {"coins": 2}, actor="worker")
    async with space._tx() as tx:
        rows = await tx.list_field_changes(wallet_id, COINS)
        assert [(row.kind, row.new_num, row.delta) for row in rows] == [
            ("change", 2, 2),
            ("initial", 0, None),
        ]


async def test_undeclared_data_keeps_old_contract(space: SpaceHandle, wallet_id: UUID) -> None:
    await space.data.save(
        wallet_id, "legacy.wallet", Wallet(coins=3), expected_version=None, schema_version=7
    )
    await space.data.save(wallet_id, "legacy.wallet", Wallet(coins=4), expected_version=1, schema_version=7)
    record = await space.data.load(wallet_id, "legacy.wallet", Wallet, schema_version=7)
    assert record is not None and (record.version, record.value.coins) == (2, 4)
    async with space._tx() as tx:
        assert await tx.list_field_changes(wallet_id, "data.legacy.wallet.coins") == []


async def test_declared_save_checks_schema_and_records_changes(space: SpaceHandle, wallet_id: UUID) -> None:
    await space.data.save(
        wallet_id,
        NAMESPACE,
        Wallet(coins=4, secret=SecretStr("first"), secret_bytes=SecretBytes(b"first")),
        expected_version=None,
        actor="import",
    )
    await space.data.save(
        wallet_id,
        NAMESPACE,
        Wallet(coins=7, secret=SecretStr("second"), secret_bytes=SecretBytes(b"second")),
        expected_version=1,
        actor="sync",
    )
    with pytest.raises(ValidationFailed):
        await space.data.save(wallet_id, NAMESPACE, Wallet.model_construct(coins=-1), expected_version=2)
    async with space._tx() as tx:
        rows = await tx.list_field_changes(wallet_id, COINS)
        assert [(r.kind, r.new_num, r.actor) for r in rows] == [
            ("change", 7, "sync"),
            ("initial", 4, "import"),
        ]
        assert (
            await tx.fields_with_history(
                wallet_id,
                [
                    "data.farm.wallet.secret",
                    "data.farm.wallet.secret_bytes",
                ],
            )
            == set()
        )
    record = await space.data.load(wallet_id, NAMESPACE, Wallet)
    assert record is not None and (record.version, record.value.coins) == (2, 7)


async def test_multiple_lease_holders_data(space: SpaceHandle, wallet_id: UUID) -> None:
    first = await space.pools.define("first", service="wallet", holder="first", max_holders=3).acquire()
    second = await space.pools.define("second", service="wallet", holder="second", max_holders=3).acquire()
    assert first.identity_id == second.identity_id == wallet_id
    assert await first.data.load(NAMESPACE, Wallet) is None
    assert await first.data.load_declared() == {NAMESPACE: None}
    assert await first.data.save(NAMESPACE, Wallet(coins=1), expected_version=None) == 1
    assert await second.data.patch(NAMESPACE, {"coins": 3}) == 2
    assert await first.data.increment(NAMESPACE, {"coins": 2}, idempotency_key="once") == 3
    assert await first.data.increment(NAMESPACE, {"coins": 2}, idempotency_key="once") == 3
    record = await second.data.load(NAMESPACE, Wallet)
    assert record is not None and record.value.coins == 5
    assert (await second.data.load_declared())[NAMESPACE] == record
    assert await space.pools.revoke_lease(first.lease_id, actor="admin", reason="остановка")
    first._lost = None  # воркер ещё не заметил отзыв, проверку должен выполнить Store
    with pytest.raises(LeaseOwnershipLost):
        await first.data.increment(NAMESPACE, {"coins": 2}, idempotency_key="once")
    assert await second.data.increment(NAMESPACE, {"coins": 1}) == 4
    await second.release()
    async with space._tx() as tx:
        rows = await tx.list_field_changes(wallet_id, COINS)
        assert [(r.new_num, r.actor, r.lease_id) for r in rows] == [
            (6, "second", second.lease_id),
            (5, "first", first.lease_id),
            (3, "second", second.lease_id),
            (1, "first", first.lease_id),
        ]


@pytest.mark.parametrize("lost", ["released", "revoked", "expired"])
async def test_lost_lease_cannot_change_data(
    space: SpaceHandle,
    wallet_id: UUID,
    backend_sessionmaker,
    lost: str,
) -> None:
    lease = await space.pools.define("lost", service="wallet", holder="worker", max_holders=3).acquire()
    await lease.data.increment(NAMESPACE, {"coins": 1}, idempotency_key="initial")
    if lost == "released":
        await lease.release()
    elif lost == "revoked":
        assert await space.pools.revoke(wallet_id, actor="admin", reason="остановка")
        lease._lost = None
    elif isinstance(space.hub.clock, FakeClock):
        space.hub.clock.advance(lease.expires_at - space.hub.clock.now() + timedelta(seconds=1))
        lease._last_ok = space.hub.clock.monotonic()
    else:
        async with backend_sessionmaker.begin() as session:
            await session.execute(
                update(LeaseRecord)
                .where(LeaseRecord.lease_id == lease.lease_id)
                .values(expires_at=func.now() - timedelta(seconds=1))
            )
    for command in (
        lambda: lease.data.save(NAMESPACE, Wallet(coins=20), expected_version=1),
        lambda: lease.data.patch(NAMESPACE, {"coins": 20}),
        lambda: lease.data.increment(NAMESPACE, {"coins": 1}, idempotency_key="initial"),
        lambda: lease.data.increment(NAMESPACE, {"coins": 20}, idempotency_key="new"),
    ):
        with pytest.raises(LeaseLost if lost == "released" else LeaseOwnershipLost):
            await command()
    record = await space.data.load(wallet_id, NAMESPACE, Wallet)
    assert record is not None and (record.version, record.value.coins) == (1, 1)
    async with space._tx() as tx:
        assert [r.new_num for r in await tx.list_field_changes(wallet_id, COINS)] == [1, 0]
