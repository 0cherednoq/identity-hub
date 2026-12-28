"""Фильтры и типизированная сортировка профиля на обоих хранилищах."""

from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_hub import (
    IdentityCreate,
    IdentityFilter,
    IdentityHub,
    Service,
    SpaceHandle,
    ValidationFailed,
)
from identity_hub.domain.query import SearchQuery
from identity_hub.read.search import AccountSearchOptions
from identity_hub.testing import MemoryStore

pytestmark = pytest.mark.conformance


class Fingerprint(BaseModel):
    browser: str | None = None
    balance: Decimal | None = None


class Profile(BaseModel):
    age: int | None = None
    ratio: float | None = None
    fingerprint: Fingerprint | None = None
    vip: bool | None = None
    day: date | None = None
    changed: datetime | None = None


class OtherProfile(BaseModel):
    age: str


@pytest.fixture
async def profile_space(backend_sessionmaker: async_sessionmaker[AsyncSession] | None) -> SpaceHandle:
    hub = IdentityHub(
        backend_sessionmaker,
        store=MemoryStore() if backend_sessionmaker is None else None,
        services=[
            Service(
                name="shop",
                title="Shop",
                profile=Profile,
                filterable_profile=frozenset(
                    {"age", "ratio", "fingerprint.browser", "fingerprint.balance", "vip", "day", "changed"}
                ),
            ),
            Service(name="other", title="Other", profile=OtherProfile, filterable_profile=frozenset({"age"})),
        ],
    )
    await hub.start()
    return hub.space(f"s-{uuid4().hex[:8]}", create=True)


@pytest.fixture
async def shop(profile_space: SpaceHandle) -> SpaceHandle:
    for ref, age in (("a", 9), ("b", 100), ("c", 25)):
        await profile_space.identities.create(
            IdentityCreate(
                service="shop",
                external_ref=ref,
                profile={"age": age, "fingerprint": {"browser": "chrome"}},
            ),
            actor="test",
        )
    return profile_space


async def test_nested_filter(shop: SpaceHandle) -> None:
    where = IdentityFilter(service="shop", profile={"fingerprint.browser": "chrome"})
    assert await shop.identities.count(where) == 3


async def test_numeric_filter(shop: SpaceHandle) -> None:
    assert await shop.identities.count(IdentityFilter(service="shop", profile={"age": 25})) == 1
    assert len((await shop.identities.search("service:shop age:25")).items) == 1


async def test_numeric_sort(shop: SpaceHandle) -> None:
    options = AccountSearchOptions(sort_by="profile:age", sort_desc=True)
    page = await shop.admin.identity_page("service:shop", options=options)
    assert [item.profile["age"] for item in page.items] == [100, 25, 9]


async def test_values_are_resolved_separately_by_service(shop: SpaceHandle) -> None:
    await shop.identities.create(
        IdentityCreate(service="other", external_ref="x", profile={"age": "25"}), actor="test"
    )
    await shop.identities.create(
        IdentityCreate(service="other", external_ref="y", profile={"age": "unknown"}), actor="test"
    )
    await shop.identities.create(
        IdentityCreate(service="shop", external_ref="z", profile={"vip": True}), actor="test"
    )
    assert {item.external_ref for item in (await shop.identities.search("age:25")).items} == {"c", "x"}
    assert {item.external_ref for item in (await shop.identities.search("age:unknown")).items} == {"y"}
    assert {item.external_ref for item in (await shop.identities.search("vip:true")).items} == {"z"}
    assert {
        item.external_ref
        for item in (await shop.identities.list(IdentityFilter(profile={"vip": True}))).items
    } == {"z"}
    assert await shop.identities.count(IdentityFilter(profile={"age": 25}, service="shop")) == 1
    assert await shop.identities.count(IdentityFilter(profile={"age": "unknown", "vip": True})) == 0
    with pytest.raises(ValidationFailed, match=r"profile\.age"):
        await shop.identities.search("service:shop age:unknown")
    with pytest.raises(ValidationFailed, match=r"profile\.age"):
        await shop.identities.list(IdentityFilter(service="shop", profile={"age": 2.5}))
    with pytest.raises(ValidationFailed, match="разные типы"):
        await shop.admin.identity_page("", options=AccountSearchOptions(sort_by="profile:age"))


@pytest.mark.parametrize(("desc", "limit"), [(False, 2), (True, 3)])
async def test_typed_sort_walks_all_pages(profile_space: SpaceHandle, desc: bool, limit: int) -> None:
    profiles = {
        "a": {"age": -5, "fingerprint": {"balance": "-100.250"}},
        "b": {"age": 25, "fingerprint": {"balance": "2.02"}},
        "c": {"age": 25, "fingerprint": {"balance": "2.020"}},
        "d": {"age": 100, "fingerprint": {"balance": "10.00"}},
        "e": {},
        "f": {"age": "5", "fingerprint": {"balance": "1e999999"}},
        "g": {"age": 2.5, "fingerprint": {"balance": 7}},
        "h": {"age": False, "fingerprint": {"balance": "12 coins"}},
        "i": {"age": 50, "fingerprint": {"balance": "2.020000000000000000001"}},
    }
    ids = {}
    for ref, raw_profile in profiles.items():
        identity = await profile_space.identities.create(
            IdentityCreate(service="shop", external_ref=ref, profile=raw_profile if ref not in "fgh" else {}),
            actor="test",
        )
        ids[ref] = identity.id
        if ref in "fgh":
            async with profile_space._tx() as tx:
                assert await tx.update_identity(identity.id, {"profile": raw_profile})

    ties = sorted("bc", key=ids.__getitem__, reverse=True)
    nulls = sorted("efgh", key=ids.__getitem__, reverse=True)
    expected = ["d", "i", *ties, "a", *nulls] if desc else ["a", *ties, "i", "d", *nulls]
    for field in ("age", "fingerprint.balance"):
        assert await _refs(profile_space, field, desc=desc, limit=limit) == expected


async def _refs(space: SpaceHandle, field: str, *, desc: bool, limit: int) -> list[str]:
    refs: list[str] = []
    cursor = None
    options = AccountSearchOptions(sort_by=f"profile:{field}", sort_desc=desc)
    for _ in range(10):
        page = await space.admin.identity_page("service:shop", options=options, limit=limit, after=cursor)
        refs.extend(item.external_ref for item in page.items)
        cursor = page.next_cursor
        if cursor is None:
            return refs
    raise AssertionError("пагинация не завершилась")


async def test_date_and_datetime_sort(profile_space: SpaceHandle) -> None:
    for ref, day, changed in (
        ("a", "2024-02-29", "2026-01-01T08:00:00+03:00"),
        ("b", "2026-02-03", "2026-01-02T00:00:00+18:00"),
        ("c", "2026-01-20", "2026-01-01T04:30:00-02:00"),
    ):
        await profile_space.identities.create(
            IdentityCreate(service="shop", external_ref=ref, profile={"day": day, "changed": changed}),
            actor="test",
        )
    broken = await profile_space.identities.create(
        IdentityCreate(service="shop", external_ref="broken"), actor="test"
    )
    async with profile_space._tx() as tx:
        assert await tx.update_identity(
            broken.id, {"profile": {"day": "2026-02-29", "changed": "2026-01-01T25:00:00Z"}}
        )
    assert await _refs(profile_space, "day", desc=False, limit=2) == ["a", "c", "b", "broken"]
    assert await _refs(profile_space, "changed", desc=False, limit=2) == ["a", "b", "c", "broken"]


async def test_profile_filter_compares_typed_values(profile_space: SpaceHandle) -> None:
    profiles = {
        "utc": {"fingerprint": {"balance": "10.50"}, "changed": "2026-02-28T12:00:00Z"},
        "naive": {"fingerprint": {"balance": "10.500"}, "changed": "2026-02-28T12:00:00"},
        "different": {
            "fingerprint": {"balance": "10.5000000000000000001"},
            "changed": "2026-02-28T12:00:01Z",
        },
        "invalid": {"fingerprint": {"balance": "1e999999"}, "changed": "2026-02-30T12:00:00Z"},
        "null": {"fingerprint": {"balance": None}, "changed": None},
        "missing": {},
    }
    for ref, raw_profile in profiles.items():
        identity = await profile_space.identities.create(
            IdentityCreate(service="shop", external_ref=ref), actor="test"
        )
        async with profile_space._tx() as tx:
            assert await tx.update_identity(identity.id, {"profile": raw_profile})

    for key, value, refs in (
        ("fingerprint.balance", Decimal("10.5"), {"utc", "naive"}),
        ("changed", datetime.fromisoformat("2026-02-28T15:00:00+03:00"), {"utc", "naive"}),
        ("changed", datetime(2026, 2, 28, 12), {"utc", "naive"}),
        ("fingerprint.balance", None, {"null"}),
        ("changed", None, {"null"}),
    ):
        where = IdentityFilter(service="shop", profile={key: value})
        query = SearchQuery(services=frozenset({"shop"}), profile={key: value})
        assert await profile_space.identities.count(where) == len(refs)
        assert {item.external_ref for item in (await profile_space.identities.list(where)).items} == refs
        page = await profile_space.admin.identity_page(query)
        assert {item.external_ref for item in page.items} == refs
        assert page.total == len(refs)
        selection = await profile_space.admin.selection_snapshot(query)
        assert {entry.external_ref for entry in selection.entries} == refs
        pool = profile_space.pools.define("profile", service="shop", profile={key: value})
        assert (await pool.eligible_count(for_operation="probe")).eligible == len(refs)


async def test_numeric_filter_matches_json_ones_in_both_directions(profile_space: SpaceHandle) -> None:
    for ref, raw_value in (("int", 1), ("float", 1.0), ("bool", True), ("str", "1")):
        identity = await profile_space.identities.create(
            IdentityCreate(service="shop", external_ref=ref), actor="test"
        )
        async with profile_space._tx() as tx:
            assert await tx.update_identity(identity.id, {"profile": {"age": raw_value, "ratio": raw_value}})

    for field in ("age", "ratio"):
        for value in (1, 1.0):
            where = IdentityFilter(service="shop", profile={field: value})
            page = await profile_space.identities.list(where)
            assert {item.external_ref for item in page.items} == {"int", "float"}
