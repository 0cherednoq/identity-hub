"""Предварительная проверка и запись списка прокси."""

from __future__ import annotations

import pytest

from identity_hub import NotFound, ProxyCheckItem, ProxyCreate, SpaceHandle, ValidationFailed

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
