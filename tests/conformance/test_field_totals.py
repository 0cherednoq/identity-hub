"""BN5.5: приросты полей по часам, срезы остатков и ряды на обоих хранилищах."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.fixtures.field_history import COINS, LEDGER, NICKNAME, RATING, register_ledger

from identity_hub import (
    FieldBalance,
    FieldSeriesPoint,
    IdentityCreate,
    IdentityHub,
    Retention,
    SpaceHandle,
    ValidationFailed,
)
from identity_hub.domain.field_changes import ChangeKind, FieldChange
from identity_hub.postgres.models import FieldChangeRecord
from identity_hub.store.base import FieldChangeRow

pytestmark = pytest.mark.conformance

HOUR = timedelta(hours=1)
KEEP = timedelta(days=3650)


@pytest.fixture
async def ledger(space: SpaceHandle) -> SpaceHandle:
    await register_ledger(space.hub)
    return space


async def _now_hour(hub: IdentityHub) -> datetime:
    return (await hub._store.current_time()).astimezone(UTC).replace(minute=0, second=0, microsecond=0)


async def _create(space: SpaceHandle, ref: str) -> UUID:
    identity = await space.identities.create(IdentityCreate(service=LEDGER, external_ref=ref), actor="t")
    return identity.id


async def _backdate(
    space: SpaceHandle,
    sessionmaker: async_sessionmaker[AsyncSession] | None,
    identity_id: UUID,
    at: datetime,
    change: FieldChange,
) -> None:
    """Строка журнала с заданным временем: обычная запись ставит только текущее."""
    space_id = (await space.ref()).id
    values: dict[str, Any] = dict(
        asdict(change), space_id=space_id, service=LEDGER.name, identity_id=identity_id, changed_at=at
    )
    if sessionmaker is None:
        state = space.hub._store._state  # type: ignore[attr-defined]
        state.field_changes[state.next_field_change_id] = FieldChangeRow(
            **values, id=state.next_field_change_id
        )
        state.next_field_change_id += 1
        return
    async with sessionmaker.begin() as session:
        await session.execute(insert(FieldChangeRecord).values(values))


def _move(field: str, delta: str, *, kind: ChangeKind = "change") -> FieldChange:
    amount = Decimal(delta)
    return FieldChange(field=field, kind=kind, actor="t", old_num=Decimal(0), new_num=amount, delta=amount)


def _values(points: list[FieldSeriesPoint]) -> list[Decimal | None]:
    return [point.value for point in points]


async def test_hours_sum_changes_without_initial_and_correction(ledger: SpaceHandle) -> None:
    identity_id = await _create(ledger, "live")
    await ledger.data.patch(identity_id, "ledger.wallet", {"coins": 100}, actor="sync")  # initial
    await ledger.data.increment(identity_id, "ledger.wallet", {"coins": 50}, actor="worker")
    await ledger.data.increment(identity_id, "ledger.wallet", {"coins": -20}, actor="worker")
    await ledger.data.patch(identity_id, "ledger.wallet", {"coins": 1000}, actor="op", correction=True)
    hour = await _now_hour(ledger.hub)

    assert await ledger.fields.rebuild_hours(start=hour - HOUR, end=hour + HOUR) == 1
    points = await ledger.fields.series(LEDGER.name, COINS, start=hour - HOUR, end=hour + HOUR)
    moved = [point for point in points if point.changes]
    assert len(moved) == 1
    assert (moved[0].value, moved[0].increase, moved[0].decrease, moved[0].changes) == (
        Decimal(30),
        Decimal(50),
        Decimal(20),
        2,
    )
    # повтор даёт тот же результат
    assert await ledger.fields.rebuild_hours(start=hour - HOUR, end=hour + HOUR) == 1
    again = await ledger.fields.series(LEDGER.name, COINS, start=hour - HOUR, end=hour + HOUR)
    assert again == points


async def test_hours_follow_the_journal_by_hour(
    ledger: SpaceHandle, hub_under_test: IdentityHub, backend_sessionmaker: Any
) -> None:
    identity_id = await _create(ledger, "hours")
    hour = await _now_hour(hub_under_test)
    early = hour - 5 * HOUR
    for at, change in (
        (early, _move(COINS, "1000", kind="initial")),
        (early + timedelta(minutes=10), _move(COINS, "7")),
        (early + timedelta(minutes=20), _move(COINS, "-3")),
        (early + timedelta(minutes=30), _move(COINS, "500", kind="correction")),
        (hour - 3 * HOUR, _move(RATING, "0.1")),
        (hour - 3 * HOUR + timedelta(minutes=59), _move(RATING, "0.2")),
    ):
        await _backdate(ledger, backend_sessionmaker, identity_id, at, change)
    other = await hub_under_test.spaces.ensure("totals-other")
    await _backdate(other, backend_sessionmaker, identity_id, early, _move(COINS, "9"))

    await hub_under_test._field_totals.refresh_hours(ledger, hour + timedelta(minutes=5))

    coins = await ledger.fields.series(LEDGER.name, COINS, start=hour - 6 * HOUR, end=hour + HOUR)
    assert _values(coins) == [None, Decimal(4), 0, 0, 0, 0, 0]
    assert (coins[1].increase, coins[1].decrease, coins[1].changes) == (Decimal(7), Decimal(3), 2)
    assert (coins[2].increase, coins[2].decrease, coins[2].changes) == (0, 0, 0)
    rating = await ledger.fields.series(LEDGER.name, RATING, start=hour - 3 * HOUR, end=hour - 2 * HOUR)
    assert rating[0].value == Decimal("0.3")

    # последние два часа пересчитываются всегда, более ранние — только вручную
    await _backdate(
        ledger, backend_sessionmaker, identity_id, hour - HOUR + timedelta(minutes=5), _move(COINS, "2")
    )
    await _backdate(ledger, backend_sessionmaker, identity_id, hour - 4 * HOUR, _move(COINS, "11"))
    await hub_under_test._field_totals.refresh_hours(ledger, hour + timedelta(minutes=10))
    coins = await ledger.fields.series(LEDGER.name, COINS, start=hour - 5 * HOUR, end=hour + HOUR)
    assert _values(coins) == [Decimal(4), 0, 0, 0, Decimal(2), 0]
    await ledger.fields.rebuild_hours(start=hour - 5 * HOUR, end=hour)
    coins = await ledger.fields.series(LEDGER.name, COINS, start=hour - 5 * HOUR, end=hour + HOUR)
    assert _values(coins) == [Decimal(4), Decimal(11), 0, 0, Decimal(2), 0]

    day = await ledger.fields.series(LEDGER.name, COINS, start=hour - 5 * HOUR, end=hour, bucket="day")
    assert sum(point.value or 0 for point in day) == Decimal(17)
    assert sum(point.changes or 0 for point in day) == 4


async def test_balance_series_by_hour_and_day(ledger: SpaceHandle, hub_under_test: IdentityHub) -> None:
    accounts = {ref: await _create(ledger, ref) for ref in ("rich", "poor", "banned", "empty")}
    for ref, coins in (("rich", 100), ("poor", 50), ("banned", 30)):
        await ledger.data.patch(accounts[ref], "ledger.wallet", {"coins": coins}, actor="sync")
    async with ledger._tx() as tx:
        await tx.update_identity(accounts["banned"], {"standing": "banned"})
    hour = await _now_hour(hub_under_test)
    totals = hub_under_test._field_totals

    assert await totals.capture(ledger, hour, services=[LEDGER]) >= 2
    points = await ledger.fields.series(
        LEDGER.name, COINS, mode="balance", start=hour - HOUR, end=hour + HOUR
    )
    assert points[0] == FieldSeriesPoint(hour - HOUR, None)
    assert (points[1].value, points[1].accounts, points[1].taken_at) == (Decimal(180), 3, hour)
    assert points[1].standings == (
        FieldBalance("banned", 1, Decimal(30), Decimal(30), Decimal(30)),
        FieldBalance("good", 2, Decimal(150), Decimal(50), Decimal(100)),
    )
    # поле вошло в срез, но значений нет: ноль, а не «среза нет»
    rating = await ledger.fields.series(LEDGER.name, RATING, mode="balance", start=hour, end=hour + HOUR)
    assert (rating[0].value, rating[0].accounts, rating[0].standings) == (Decimal(0), 0, ())

    day = hour.replace(hour=0) - timedelta(days=3)
    await totals.capture(ledger, day + 5 * HOUR, services=[LEDGER])
    await ledger.data.increment(accounts["rich"], "ledger.wallet", {"coins": 7}, actor="worker")
    await totals.capture(ledger, day + 20 * HOUR, services=[LEDGER])
    await ledger.data.increment(accounts["rich"], "ledger.wallet", {"coins": 3}, actor="worker")
    await totals.capture(ledger, day + 24 * HOUR, services=[LEDGER])  # конец суток
    await totals.capture(ledger, day + 26 * HOUR, services=[LEDGER])  # повтор среза заменяет строки
    daily = await ledger.fields.series(
        LEDGER.name, COINS, mode="balance", start=day - HOUR, end=day + 48 * HOUR, bucket="day"
    )
    assert [(point.start, point.value, point.taken_at) for point in daily] == [
        (day - 24 * HOUR, None, None),
        (day, Decimal(190), day + 24 * HOUR),
        (day + 24 * HOUR, Decimal(190), day + 26 * HOUR),
    ]
    async with ledger._tx(own=True) as tx:
        assert list(await tx.read_field_samples(LEDGER.name, NICKNAME, day, hour + HOUR)) == []


async def test_series_validates_arguments(ledger: SpaceHandle, hub_under_test: IdentityHub) -> None:
    hour = await _now_hour(hub_under_test)
    with pytest.raises(ValidationFailed, match="1000"):
        await ledger.fields.series(LEDGER.name, COINS, start=hour - 1000 * HOUR, end=hour + HOUR)
    assert (
        len(await ledger.fields.series(LEDGER.name, COINS, start=hour - 999 * HOUR, end=hour + HOUR)) == 1000
    )
    with pytest.raises(ValidationFailed, match="числовых"):
        await ledger.fields.series(LEDGER.name, NICKNAME, start=hour, end=hour + HOUR)
    with pytest.raises(ValidationFailed, match="история"):
        await ledger.fields.series(LEDGER.name, "profile.city", start=hour, end=hour + HOUR)
    with pytest.raises(ValidationFailed, match="каталоге"):
        await ledger.fields.series(LEDGER.name, "data.ledger.wallet.gems", start=hour, end=hour + HOUR)
    with pytest.raises(ValidationFailed, match="mode"):
        await ledger.fields.series(LEDGER.name, COINS, mode="sum", start=hour, end=hour + HOUR)  # type: ignore[arg-type]
    with pytest.raises(ValidationFailed, match="bucket"):
        await ledger.fields.series(LEDGER.name, COINS, start=hour, end=hour + HOUR, bucket="week")  # type: ignore[arg-type]
    with pytest.raises(ValidationFailed, match="период"):
        await ledger.fields.series(LEDGER.name, COINS, start=hour.replace(tzinfo=None), end=hour + HOUR)
    with pytest.raises(ValidationFailed, match="период"):
        await ledger.fields.rebuild_hours(start=hour, end=hour)
    with pytest.raises(ValidationFailed, match="force"):
        await ledger.fields.rebuild_hours(start=hour - timedelta(days=400), end=hour)
    assert await ledger.fields.rebuild_hours(start=hour - timedelta(days=400), end=hour, force=True) == 0
    # будущие часы не отмечаются пересчитанными
    assert await ledger.fields.rebuild_hours(start=hour + 2 * HOUR, end=hour + 3 * HOUR) == 0
    future = await ledger.fields.series(LEDGER.name, COINS, start=hour + 2 * HOUR, end=hour + 3 * HOUR)
    assert future[0].value is None


def test_retention_terms_for_hours_and_samples() -> None:
    assert Retention().field_hours == timedelta(days=730)
    assert Retention().field_samples == timedelta(days=730)


async def test_retention_removes_hours_and_samples(ledger: SpaceHandle, hub_under_test: IdentityHub) -> None:
    hour = await _now_hour(hub_under_test)
    await ledger.fields.rebuild_hours(start=hour - HOUR, end=hour + HOUR)
    await hub_under_test._field_totals.capture(ledger, hour, services=[LEDGER])
    store = hub_under_test._store
    names = frozenset({"field_hours", "field_samples"})

    kept = await store.cleanup_maintenance({"field_hours": KEEP, "field_samples": KEEP}, names)
    assert kept == {"field_hours": 0, "field_samples": 0}
    removed = await store.cleanup_maintenance(
        {"field_hours": timedelta(hours=-2), "field_samples": timedelta(hours=-2)}, names, batch_size=1
    )
    assert removed["field_hours"] >= 2 and removed["field_samples"] >= 1
    points = await ledger.fields.series(LEDGER.name, COINS, start=hour - HOUR, end=hour + HOUR)
    assert _values(points) == [None, None]
    balance = await ledger.fields.series(LEDGER.name, COINS, mode="balance", start=hour, end=hour + HOUR)
    assert balance[0].value is None

    report = await hub_under_test.maintenance.run_all()
    assert {"field_hours", "field_samples"} <= set(report.counts)


async def test_run_due_fills_current_hour_once_per_interval(
    ledger: SpaceHandle, hub_under_test: IdentityHub
) -> None:
    identity_id = await _create(ledger, "due")
    await ledger.data.patch(identity_id, "ledger.wallet", {"coins": 40}, actor="sync")
    totals = hub_under_test._field_totals

    assert await totals.run_due() >= 1
    assert await totals.run_due() == 0  # интервал ещё не прошёл
    hour = await _now_hour(hub_under_test)
    increase = await ledger.fields.series(LEDGER.name, COINS, start=hour - HOUR, end=hour + HOUR)
    assert all(point.value is not None for point in increase)
    balance = await ledger.fields.series(
        LEDGER.name, COINS, mode="balance", start=hour - HOUR, end=hour + HOUR
    )
    assert [point.value for point in balance] in ([None, Decimal(40)], [Decimal(40), None])


async def test_refresh_skips_space_without_history(space: SpaceHandle, hub_under_test: IdentityHub) -> None:
    await space.ref()
    now = await hub_under_test._store.current_time()

    assert await hub_under_test._field_totals.refresh_hours(space, now) == 0
    async with space._tx(own=True) as tx:
        assert await tx.field_hours_bounds() == (None, None)
