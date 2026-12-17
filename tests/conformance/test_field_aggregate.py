"""Итоги по полям на обоих хранилищах."""

from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from typing import Annotated, Literal
from uuid import uuid4

import pytest
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_hub import (
    AggregateGroup,
    DataField,
    FieldAggregate,
    IdentityCreate,
    IdentityHub,
    Measure,
    MeasureResult,
    Service,
    SpaceHandle,
    ValidationFailed,
)
from identity_hub.read.search import AccountSearchOptions
from identity_hub.testing import MemoryStore

pytestmark = pytest.mark.conformance


class Balance(BaseModel):
    value: Annotated[Decimal | None, DataField("Баланс", aggregate={"sum", "avg", "min", "max"})] = None


class Wallet(BaseModel):
    nested: Balance | None = None
    bucket: int | None = None


class Profile(BaseModel):
    coins: Annotated[int | None, DataField("Монеты", aggregate={"sum", "avg"})] = None
    day: Annotated[date | None, DataField("Дата", aggregate={"min", "max"})] = None
    stamp: Annotated[datetime | None, DataField("Время", aggregate={"min", "max"})] = None
    rank: Literal["gold", "silver", 1, True] | None = None
    name: str | None = None
    flag: bool | None = None
    unmarked: int = 0


class Attributes(BaseModel):
    score: Annotated[float | None, DataField("Счёт", aggregate={"min", "max"})] = None


@pytest.fixture
async def aggregate_space(backend_sessionmaker: async_sessionmaker[AsyncSession] | None) -> SpaceHandle:
    hub = IdentityHub(
        backend_sessionmaker,
        store=MemoryStore() if backend_sessionmaker is None else None,
        services=[
            Service(
                name="shop",
                title="Магазин",
                profile=Profile,
                attributes=Attributes,
                filterable_profile=frozenset({"flag"}),
                data={"farm.wallet": Wallet, **{f"wallet_{i}": Wallet for i in range(5)}},
            ),
            Service(name="other", title="Другой", profile=Profile),
        ],
    )
    await hub.start()
    return hub.space(f"s-{uuid4().hex[:8]}", create=True)


async def test_measures_read_typed_values_and_survive_old_data(aggregate_space: SpaceHandle) -> None:
    space = aggregate_space
    first, second, broken, empty = (
        await space.identities.create_many(
            (
                IdentityCreate(
                    service="shop",
                    external_ref="a",
                    profile={"coins": 4, "day": "2024-02-29", "stamp": "2024-03-01T00:30:00+02:00"},
                    attributes={"score": -1.25},
                ),
                IdentityCreate(
                    service="shop",
                    external_ref="b",
                    profile={"coins": 9, "day": "2024-03-01", "stamp": "2024-02-29T23:00:00Z"},
                    attributes={"score": 2},
                ),
                IdentityCreate(service="shop", external_ref="c"),
                IdentityCreate(service="shop", external_ref="d"),
            ),
            actor="test",
        )
    ).created
    await space.data.save(
        first.id,
        "farm.wallet",
        Wallet(nested=Balance(value=Decimal("10.50")), bucket=9),
        expected_version=None,
    )
    await space.data.save(
        second.id,
        "farm.wallet",
        Wallet(nested=Balance(value=Decimal("2.025")), bucket=9),
        expected_version=None,
    )
    async with space._tx() as tx:
        assert await tx.update_identity(
            broken.id, {"profile": {"coins": "12", "day": "2023-02-29", "stamp": "0001-01-01T00:00:00+01:00"}}
        )
        assert await tx.save_data(broken.id, "farm.wallet", {"nested": {"value": "12 coins"}}, 1, None)
        assert await tx.update_identity(empty.id, {"profile": {"coins": None}})

    balance = "data.farm.wallet.nested.value"
    measures = (
        Measure("profile.coins", "sum"),
        Measure("profile.coins", "avg"),
        Measure("profile.coins", "count"),
        Measure(balance, "sum"),
        Measure(balance, "avg"),
        Measure("data.farm.wallet.nested", "count"),
        Measure("attributes.score", "min"),
        Measure("attributes.score", "max"),
        Measure("profile.day", "min"),
        Measure("profile.day", "max"),
        Measure("profile.stamp", "min"),
        Measure("profile.stamp", "max"),
    )
    with localcontext(prec=2):
        totals = await space.fields.aggregate("shop", measures=measures)
    assert totals == FieldAggregate(
        AggregateGroup(
            None,
            4,
            (
                MeasureResult(Decimal(13), 2, 1),
                MeasureResult(Decimal("6.5"), 2, 1),
                MeasureResult(3, 3, 0),
                MeasureResult(Decimal("12.525"), 2, 1),
                MeasureResult(Decimal("6.2625"), 2, 1),
                MeasureResult(3, 3, 0),
                MeasureResult(Decimal("-1.25"), 2, 0),
                MeasureResult(Decimal(2), 2, 0),
                MeasureResult(date(2024, 2, 29), 2, 1),
                MeasureResult(date(2024, 3, 1), 2, 1),
                MeasureResult(datetime(2024, 2, 29, 22, 30, tzinfo=UTC), 2, 1),
                MeasureResult(datetime(2024, 2, 29, 23, tzinfo=UTC), 2, 1),
            ),
        ),
        (),
    )
    by_bucket = await space.fields.aggregate(
        "shop", measures=(Measure(balance, "avg"),), group_by="data.farm.wallet.bucket"
    )
    assert by_bucket.groups == (
        AggregateGroup(9, 2, (MeasureResult(Decimal("6.2625"), 2, 0),)),
        AggregateGroup(None, 2, (MeasureResult(None, 0, 1),)),
    )
    assert type(by_bucket.groups[0].key) is int
    empty_result = await space.fields.aggregate(
        "shop", measures=measures[:3], group_by="service", query="service:other"
    )
    assert empty_result == FieldAggregate(
        AggregateGroup(
            None, 0, (MeasureResult(None, 0, 0), MeasureResult(None, 0, 0), MeasureResult(0, 0, 0))
        ),
        (),
    )


async def test_groups_share_account_page_conditions(aggregate_space: SpaceHandle) -> None:
    space = aggregate_space
    await space.identities.create_many(
        (
            IdentityCreate(
                service=service,
                external_ref=f"a{index}",
                lifecycle=lifecycle,
                tags=tags,
                profile={"rank": rank, "coins": index, "flag": flag, "day": "2024-02-29"},
            )
            for index, (service, lifecycle, tags, rank, flag) in enumerate(
                (
                    ("shop", "ready", ("test",), "gold", True),
                    ("shop", "ready", ("test",), "gold", True),
                    ("shop", "ready", ("test",), "silver", True),
                    ("shop", "ready", ("test",), None, True),
                    ("shop", "ready", ("test",), "gold", False),
                    ("shop", "ready", (), "gold", True),
                    ("shop", "provisioning", ("test",), "gold", True),
                    ("other", "ready", ("test",), "gold", True),
                )
            )
        ),
        actor="test",
    )
    options = AccountSearchOptions(leased=False, sort_by="profile:flag")
    query = "lifecycle:ready tag:test flag:true"
    page = await space.admin.account_page(f"service:shop {query}", options=options, limit=1, count=True)
    measures = (Measure("profile.coins", "sum"),)
    result = await space.fields.aggregate(
        "shop", measures=measures, group_by="profile.rank", query=query, options=options
    )
    assert result.total.accounts == page.total == 4
    assert result.groups == (
        AggregateGroup("gold", 2, (MeasureResult(Decimal(1), 2, 0),)),
        AggregateGroup("silver", 1, (MeasureResult(Decimal(2), 1, 0),)),
        AggregateGroup(None, 1, (MeasureResult(Decimal(3), 1, 0),)),
    )
    for field, key in (
        ("lifecycle", "ready"),
        ("service", "shop"),
        ("profile.flag", True),
        ("profile.day", date(2024, 2, 29)),
    ):
        grouped = await space.fields.aggregate(
            "shop", measures=measures, group_by=field, query=query, options=options
        )
        assert grouped.groups == (AggregateGroup(key, 4, result.total.measures),)
    options = AccountSearchOptions(leased=True)
    page = await space.admin.account_page(f"service:shop {query}", options=options, count=True)
    result = await space.fields.aggregate("shop", measures=measures, query=query, options=options)
    assert result.total.accounts == page.total == 0


async def test_group_limit_reserves_null_and_rolls_up_other(aggregate_space: SpaceHandle) -> None:
    space = aggregate_space
    await space.identities.create_many(
        (
            IdentityCreate(service="shop", external_ref=str(i), profile={"coins": i, "name": f"{i:02}"})
            for i in range(52)
        ),
        actor="test",
    )
    await space.identities.create_many(
        (
            IdentityCreate(service="shop", external_ref="duplicate", profile={"coins": 1, "name": "51"}),
            IdentityCreate(service="shop", external_ref="null"),
        ),
        actor="test",
    )
    measures = (Measure("profile.coins", "sum"), Measure("profile.coins", "avg"))
    result = await space.fields.aggregate("shop", measures=measures, group_by="profile.name")
    assert result.total.accounts == 54
    assert len(result.groups) == 51
    assert [group.key for group in result.groups[:-1]] == ["51", *(f"{i:02}" for i in range(48)), None]
    assert result.groups[-1] == AggregateGroup(
        None,
        3,
        (MeasureResult(Decimal(147), 3, 0), MeasureResult(Decimal(49), 3, 0)),
        other=True,
    )


async def test_validates_measures_group_and_namespace_limit(aggregate_space: SpaceHandle) -> None:
    space = aggregate_space
    for measure in (
        Measure("profile.unknown", "count"),
        Measure("profile.rank", "sum"),
        Measure("profile.unmarked", "sum"),
        Measure("profile.coins", "min"),
    ):
        with pytest.raises(ValidationFailed, match=measure.field):
            await space.fields.aggregate("shop", measures=(measure,))
    with pytest.raises(ValidationFailed, match=r"profile\.stamp"):
        await space.fields.aggregate("shop", measures=(), group_by="profile.stamp")
    measures = tuple(Measure(f"data.wallet_{i}.nested.value", "sum") for i in range(5))
    with pytest.raises(ValidationFailed, match="пяти неймспейсов"):
        await space.fields.aggregate(
            "shop", measures=(*measures, Measure("data.farm.wallet.nested.value", "sum"))
        )
    result = await space.fields.aggregate("shop", measures=measures)
    assert result.total.measures == (MeasureResult(None, 0, 0),) * 5
