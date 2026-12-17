"""Предварительная проверка и запись списка прокси."""

from __future__ import annotations

import pytest
from tests.fixtures.api import register

from identity_hub import AlreadyExists, NotFound, ProxyCheckItem, ProxyCreate, SpaceHandle, ValidationFailed
from identity_hub.proxy_allocator import reserve
from identity_hub.read.events import EventFilters

pytestmark = pytest.mark.conformance


async def test_check_matches_write_without_creating_group(space: SpaceHandle) -> None:
    existing = await space.proxies.create("http://u0:old@gate.example:80", group="original")
    items: list[str | ProxyCreate] = [
        "http://u0:new@GATE.example:80",
        ProxyCreate("http", "gate.example", 80, username="u1", password="pw"),
        "http://u2:pw@gate.example:80",
        "http://u1:another@gate.example:80",
        "http://u0:another@gate.example:80",
    ]
    invalid = "http://user:secret@gate.example:invalid"
    check = await space.proxies.check([*items, invalid], group="target")

    assert check.items[:5] == [
        ProxyCheckItem(0, "existing", id=existing.id, group="original"),
        ProxyCheckItem(1, "new"),
        ProxyCheckItem(2, "new"),
        ProxyCheckItem(3, "duplicate", duplicate_of=1),
        ProxyCheckItem(4, "duplicate", duplicate_of=0),
    ]
    error = check.items[5]
    assert (error.index, error.match) == (5, "error")
    assert error.error and "secret" not in repr(check)
    assert [g.name for g in await space.proxies.list_groups()] == ["original"]
    assert [p.id for p in (await space.proxies.list()).items] == [existing.id]

    with pytest.raises(ValidationFailed) as failure:
        await space.proxies.create_many([*items, invalid], group="target", on_conflict="skip")
    assert str(failure.value) == error.error
    written = await space.proxies.create_many(items, group="target", on_conflict="skip")
    assert [item.created for item in written.items] == [item.match == "new" for item in check.items[:5]]
    assert written.items[0].id == written.items[4].id == existing.id
    assert written.items[1].id == written.items[3].id != written.items[2].id


async def test_check_is_scoped_and_does_not_create_space(space: SpaceHandle) -> None:
    url = "socks5://user:pass@gate.example:1080"
    await space.proxies.create(url, group="gate")
    other = space.hub.space(f"{space.slug}-other", create=True)

    assert (await other.proxies.check([url], group="gate")).items == [ProxyCheckItem(0, "new")]
    with pytest.raises(NotFound):
        await space.hub.spaces.get(other.slug)

    await other.ref()
    assert (await other.proxies.check([url], group="gate")).items == [ProxyCheckItem(0, "new")]
    assert await other.proxies.list_groups() == []


async def test_import_updates_only_first_match_and_respects_country_priority(space: SpaceHandle) -> None:
    existing = await space.proxies.create(
        "http://u0:old@gate.example:80",
        group="original",
        max_identities=5,
        kind="datacenter",
        country="DE",
        country_source="proxy_ip",
    )
    changed = ProxyCreate.from_url(
        "http://u0:changed@gate.example:80", kind="mobile", country="fr", country_source="exit_ip"
    )
    items = [changed, "http://u0:duplicate@gate.example:80", "http://u1:pw@gate.example:80"]
    check = await space.proxies.check(items, group="target")
    assert [item.match for item in check.items] == ["existing", "duplicate", "new"]

    with pytest.raises(AlreadyExists):
        await space.proxies.create_many([changed], group="target")
    skipped = await space.proxies.create_many([changed], group="original", on_conflict="skip")
    assert skipped.skipped == [existing.id] and skipped.updated == []
    assert await space.proxies.url(existing.id) == "http://u0:old@gate.example:80"

    result = await space.proxies.create_many(items, group="target", on_existing="update", actor="operator")
    (updated,) = result.updated
    (created,) = result.created
    assert [item.id for item in result.items] == [existing.id, existing.id, created.id]
    assert [item.created for item in result.items] == [False, False, True]
    assert result.skipped == [existing.id]
    assert updated == await space.proxies.get(existing.id)
    assert (updated.group, updated.kind, updated.max_identities) == ("original", "mobile", 5)
    assert (updated.country, updated.country_source) == ("FR", "exit_ip")
    assert await space.proxies.url(existing.id) == "http://u0:changed@gate.example:80"

    less_precise = ProxyCreate.from_url("http://u0@gate.example:80", country="GB", country_source="proxy_ip")
    retry = await space.proxies.create_many([less_precise], group="unused", on_existing="update")
    assert retry.updated == [] and retry.skipped == [existing.id]
    assert (await space.proxies.get(existing.id)) == updated
    assert await space.proxies.url(existing.id) == "http://u0:changed@gate.example:80"
    assert [group.name for group in await space.proxies.list_groups()] == ["original", "target"]
    (event,) = (await space.admin.event_page(filters=EventFilters(type="proxy.updated"))).items
    assert event.actor == "operator"
    assert set(event.data["fields"]) == {"credentials", "kind", "country", "country_source"}
    assert "changed" not in str(event.data)


async def test_import_rolls_back_new_rows_when_password_change_requires_drain(space: SpaceHandle) -> None:
    await space.proxies.create_group("managed")
    existing = await space.proxies.create("http://user:old@gate.example:80", group="managed")
    identity = await register(
        space, service="fake_tg", external_ref="import", lifecycle="ready", session={"auth_key": "k"}
    )
    lease = await space.pools.define("import", service="fake_tg").acquire(among=[identity.identity_id])
    try:
        async with space._tx() as tx:
            await reserve(tx, identity.identity_id, "managed", owner_lease_id=lease.lease_id)
        with pytest.raises(ValidationFailed, match="requires drain"):
            await space.proxies.create_many(
                ["http://new.example:80", "http://user:new@gate.example:80"],
                group="target",
                on_existing="update",
            )
        assert [group.name for group in await space.proxies.list_groups()] == ["managed"]
        assert [proxy.id for proxy in (await space.proxies.list()).items] == [existing.id]
        assert await space.proxies.url(existing.id) == "http://user:old@gate.example:80"
    finally:
        await lease.release()
