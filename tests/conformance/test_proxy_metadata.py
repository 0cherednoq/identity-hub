"""Метаданные, группы и сохранённые правила на обоих хранилищах."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from tests.fixtures.api import register

from identity_hub import (
    AlreadyExists,
    ConcurrentModification,
    ImportRecord,
    NotFound,
    ProxyCreate,
    ProxyPolicy,
    SpaceHandle,
    ValidationFailed,
)
from identity_hub.read.proxies import ProxyFilters

pytestmark = pytest.mark.conformance


async def test_group_metadata_and_defaults(space: SpaceHandle) -> None:
    group = await space.proxies.create_group(
        "gate",
        title="Шлюз",
        access=["fake_tg"],
        provider_url="https://provider.example",
        default_kind="mobile",
    )
    assert group.capacity_accounting == "allocations"
    assert group.created_at == group.updated_at and group.created_at is not None
    assert group.access == ("fake_tg",)
    assert await space.proxies.get_group("gate") == group
    assert await space.proxies.list_groups() == [group]
    with pytest.raises(AlreadyExists):
        await space.proxies.create_group("gate")

    first = await space.proxies.create("http://gate.example:80", group="gate")
    batch = await space.proxies.create_many(
        ["http://gate.example:81", ProxyCreate.from_url("http://gate.example:82", kind="datacenter")],
        group="gate",
    )
    assert first.kind == "mobile"
    assert [proxy.kind for proxy in batch.created] == ["mobile", "datacenter"]
    updated = await space.proxies.update_group(
        "gate", title="Новый шлюз", access=None, provider_url=None, default_kind="residential"
    )
    assert updated.name == group.name and updated.created_at == group.created_at
    assert updated.revision == group.revision
    assert (updated.title, updated.access, updated.provider_url) == ("Новый шлюз", None, None)
    assert (await space.proxies.get(first.id)).kind == "mobile"
    last, created = await space.proxies.ensure("http://gate.example:83", group="gate")
    assert created and last.kind == "residential"
    with pytest.raises(ValidationFailed, match="не пуста"):
        await space.proxies.delete_group("gate")

    other = space.hub.space(f"other-{uuid4().hex[:8]}", create=True)
    await other.proxies.create_group("gate", default_kind="datacenter")
    for proxy in [first, *batch.created, last]:
        await space.proxies.delete(proxy.id, actor="op")
    await space.proxies.delete_group("gate")
    assert await space.proxies.list_groups() == []
    with pytest.raises(NotFound):
        await space.proxies.get_group("gate")
    assert (await other.proxies.get_group("gate")).default_kind == "datacenter"


async def test_country_priority_reset_and_read_projections(space: SpaceHandle) -> None:
    proxy = await space.proxies.create(
        "http://gate.example:80",
        group="gate",
        max_identities=None,
        kind="residential",
        country="de",
        country_source="proxy_ip",
    )
    assert (proxy.country, proxy.country_source) == ("DE", "proxy_ip")
    assert proxy.down_since is None and proxy.resting_until is None
    await space.proxies.update(proxy.id, country="FR", country_source="exit_ip", actor="op")
    await space.proxies.update(proxy.id, country="UA", country_source="proxy_ip", actor="op")
    assert (await space.proxies.get(proxy.id)).country == "FR"
    await space.proxies.update(proxy.id, country="PL", kind="mobile", actor="op")
    await space.proxies.update(proxy.id, country="GB", country_source="exit_ip", actor="op")
    (listed,) = (await space.proxies.list(kind="mobile", country="pl", status="alive")).items
    assert (listed.id, listed.country_source, listed.max_identities) == (proxy.id, "manual", None)
    assert listed.available_capacity is None
    assert not (await space.proxies.list(country="GB")).items
    detail = (await space.admin.proxy_detail(proxy.id)).proxy
    assert (detail.kind, detail.country, detail.country_source) == ("mobile", "PL", "manual")
    overview = await space.admin.proxy_overview(
        filters=ProxyFilters(country="pl", kind="mobile", capacity="available")
    )
    assert overview.items == (detail,)
    (pool,) = overview.pools
    assert pool.available_capacity is None and pool.utilization is None
    assert not (await space.admin.proxy_overview(filters=ProxyFilters(capacity="full"))).items
    with pytest.raises(ValidationFailed):
        await space.proxies.update(proxy.id, country="ZZ", actor="op")
    same = await space.proxies.update(proxy.id, password=None, actor="op")
    assert same.country == "PL"
    changed = await space.proxies.update(proxy.id, port=81, actor="op")
    assert (changed.country, changed.country_source, changed.kind) == (None, None, "mobile")
    changed = await space.proxies.update(
        proxy.id, host="new.example", country="DE", country_source="proxy_ip", actor="op"
    )
    assert (changed.country, changed.country_source) == ("DE", "proxy_ip")


async def test_proxy_overview_filters_by_scheme(space: SpaceHandle) -> None:
    socks = await space.proxies.create("socks5://gate.example:1080", group="gate")
    await space.proxies.create("http://gate.example:80", group="gate")
    overview = await space.admin.proxy_overview(filters=ProxyFilters(scheme="socks5", pool="gate"))
    assert [card.id for card in overview.items] == [socks.id]
    assert not (await space.admin.proxy_overview(filters=ProxyFilters(scheme="https"))).items
    with pytest.raises(ValidationFailed, match="протокол"):
        await space.admin.proxy_overview(filters=ProxyFilters(scheme="ftp"))


async def test_proxy_creation_capacity_defaults(space: SpaceHandle) -> None:
    default = await space.proxies.create("http://gate.example:80", group="gate")
    assert default.max_identities == 3
    ensured, created = await space.proxies.ensure("http://gate.example:81", group="gate")
    assert created and ensured.max_identities == 3
    unlimited, created = await space.proxies.ensure(
        "http://gate.example:82", group="gate", max_identities=None
    )
    assert created and unlimited.max_identities is None

    batch = await space.proxies.create_many(
        [
            "http://gate.example:83",
            ProxyCreate.from_url("http://gate.example:84"),
            ProxyCreate("http", "gate.example", 85, max_identities=None),
            ProxyCreate.from_url("http://gate.example:86", max_identities=None),
        ],
        group="gate",
    )
    assert [item.max_identities for item in batch.created] == [3, 3, None, None]
    batch = await space.proxies.create_many(
        [ProxyCreate("http", "gate.example", 87), ProxyCreate.from_url("http://gate.example:88")],
        group="gate",
        max_identities=None,
    )
    assert [item.max_identities for item in batch.created] == [None, None]


@pytest.mark.parametrize("managed", [False, True])
async def test_unlimited_proxy_accepts_more_than_three_bindings(space: SpaceHandle, managed: bool) -> None:
    if managed:
        await space.proxies.create_group("gate")
    proxy = await space.proxies.create("http://gate.example:80", group="gate", max_identities=None)
    for index in range(4):
        identity = await register(space, service="fake_tg", external_ref=f"test-{index}")
        await space.proxies.rebind(identity.identity_id, proxy.id, reason="тест", actor="op")
    identity = await register(
        space, service="fake_tg", external_ref="ready", lifecycle="ready", session={"auth_key": "k"}
    )
    pool = space.pools.define("pool", service="fake_tg", proxy_policy=ProxyPolicy(group="gate"))
    async with pool.lease(among=[identity.identity_id]) as lease:
        assert lease.proxy_id == proxy.id
    card = (await space.admin.proxy_detail(proxy.id)).proxy
    assert card.bound_count == 5 and card.max_identities is None
    assert (await space.proxies.update(proxy.id, max_identities=5, actor="op")).max_identities == 5
    assert (await space.proxies.update(proxy.id, max_identities=None, actor="op")).max_identities is None


@pytest.mark.parametrize("unlimited", [False, True])
async def test_import_proxy_capacity_and_group_kind(space: SpaceHandle, unlimited: bool) -> None:
    service = replace(
        space.hub.service("fake_tg"), name="metadata_import", proxy_policy=ProxyPolicy(group="gate")
    )
    space.hub.register_service(service)
    await space.hub.start()
    await space.proxies.create_group("gate", default_kind="datacenter")
    capacity: dict[str, int | None] = {"max_identities": None} if unlimited else {}
    report = await space.imports.run(
        service=service,
        records=[ImportRecord(f"import-{index}", proxy="http://import.example:80") for index in range(4)],
        proxy_binding="trusted",
        proxy_binding_reason="перенос",
        actor="op",
        **capacity,
    )
    assert len(report.created) == (4 if unlimited else 3)
    assert len(report.failed) == (0 if unlimited else 1)
    (proxy,) = (await space.proxies.list(group="gate")).items
    assert proxy.kind == "datacenter"
    assert (proxy.bound_count, proxy.max_identities) == ((4, None) if unlimited else (3, 3))


class _ProxyFileImporter:
    def can_import(self, path: Path) -> bool:
        return path.suffix == ".txt"

    def read(self, path: Path) -> list[ImportRecord]:
        return [ImportRecord(path.stem, proxy=path.read_text(encoding="utf-8"))]


@pytest.mark.parametrize("unlimited", [False, True])
async def test_import_files_proxy_capacity(space: SpaceHandle, tmp_path: Path, unlimited: bool) -> None:
    service = replace(space.hub.service("fake_tg"), name="file_import", importers=(_ProxyFileImporter(),))
    space.hub.register_service(service)
    await space.hub.start()
    path = tmp_path / "import.txt"
    path.write_text("http://import.example:80", encoding="utf-8")
    capacity: dict[str, int | None] = {"max_identities": None} if unlimited else {}
    report = await space.imports.run_files(service=service, paths=[path], actor="op", **capacity)
    assert len(report.created) == 1 and not report.failed
    (proxy,) = (await space.proxies.list()).items
    assert proxy.max_identities == (None if unlimited else 3)


async def test_policy_revision_is_global_and_atomic(space: SpaceHandle) -> None:
    other = space.hub.space(f"other-{uuid4().hex[:8]}", create=True)
    async with space._tx() as tx:
        assert await tx.get_service_proxy_policy("fake_tg") is None
        initial = await tx.put_service_proxy_policy(
            "fake_tg", {"selection": {"groups": ["gate"]}}, expected_revision=0, actor="op"
        )
        assert initial.revision == 1 and initial.updated_by == "op"
    async with other._tx() as tx:
        assert await tx.get_service_proxy_policy("fake_tg") == initial
        assert await tx.get_service_proxy_policy("fake_exchange") is None
        with pytest.raises(ConcurrentModification):
            await tx.put_service_proxy_policy("fake_tg", {}, expected_revision=0, actor="op")

    async def write(handle: SpaceHandle, actor: str) -> str:
        async with handle._tx() as tx:
            row = await tx.put_service_proxy_policy(
                "fake_tg", {"replacement": {}}, expected_revision=1, actor=actor
            )
            assert row.revision == 2 and row.updated_at >= initial.updated_at
            return row.updated_by

    results = await asyncio.gather(write(space, "first"), write(other, "second"), return_exceptions=True)
    assert sum(isinstance(result, ConcurrentModification) for result in results) == 1
    (winner,) = [result for result in results if isinstance(result, str)]
    async with space._tx() as tx:
        row = await tx.get_service_proxy_policy("fake_tg")
        assert row is not None and (row.settings, row.updated_by) == ({"replacement": {}}, winner)
