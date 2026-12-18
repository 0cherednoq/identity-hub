"""F6.1 (R1-07): пространство создаётся только явно; опечатка в slug — `NotFound`."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from identity_hub import AlreadyExists, IdentityCreate, IdentityHub, NotFound, ValidationFailed
from identity_hub.read.events import EventFilters


def _slug() -> str:
    return f"sp-{uuid4().hex[:8]}"


pytestmark = pytest.mark.conformance


async def test_typo_in_slug_is_not_found(hub_under_test: IdentityHub) -> None:
    production = await hub_under_test.spaces.create("production", "Production")
    await production.identities.create(IdentityCreate(service="fake_tg", external_ref="+1"), actor="test")

    typo = hub_under_test.space("prodution")

    with pytest.raises(NotFound):
        await typo.identities.search("")
    assert await hub_under_test.get_space("prodution") is None  # обращение не создало пространство


async def test_spaces_create_ensure_get(hub_under_test: IdentityHub) -> None:
    slug = _slug()
    with pytest.raises(NotFound):
        await hub_under_test.spaces.get(slug)

    created = await hub_under_test.spaces.create(slug, "Первое")
    with pytest.raises(AlreadyExists):
        await hub_under_test.spaces.create(slug, "Второе")
    ensured = await hub_under_test.spaces.ensure(slug, "Не меняется")
    found = await hub_under_test.spaces.get(slug)

    assert (await created.ref()).id == (await ensured.ref()).id == (await found.ref()).id
    assert (await found.ref()).title == "Первое"


async def test_space_with_create_keeps_lazy_creation(hub_under_test: IdentityHub) -> None:
    slug = _slug()
    space = hub_under_test.space(slug, "Лениво", create=True)

    await space.identities.create(IdentityCreate(service="fake_tg", external_ref="+2"), actor="test")

    assert (await hub_under_test.spaces.get(slug)).slug == slug


async def test_spaces_update_renames_and_changes_timezone(hub_under_test: IdentityHub) -> None:
    slug = _slug()
    created = await hub_under_test.spaces.create(slug, "Старое")
    space_id = (await created.ref()).id

    updated = await hub_under_test.spaces.update(
        slug, title="  Новое  ", timezone="Europe/Moscow", actor="оператор", reason="переезд"
    )

    ref = await updated.ref()
    assert (ref.id, ref.slug, ref.title, ref.timezone) == (space_id, slug, "Новое", "Europe/Moscow")
    assert (await (await hub_under_test.spaces.get(slug)).ref()).title == "Новое"
    (listed,) = [info for info in await hub_under_test.list_spaces() if info.slug == slug]
    assert (listed.title, listed.timezone) == ("Новое", "Europe/Moscow")
    stored = await hub_under_test._store.get_space(slug)
    assert stored is not None and (stored.title, stored.timezone) == ("Новое", "Europe/Moscow")

    page = await updated.admin.event_page(filters=EventFilters(type="space.updated"))
    (event,) = page.items
    assert event.actor == "оператор"
    assert event.data == {
        "changed_fields": ["title", "timezone"],
        "title": "Новое",
        "timezone": "Europe/Moscow",
        "previous": {"title": "Старое", "timezone": "UTC"},
        "reason": "переезд",
    }

    await hub_under_test.spaces.update(slug, title="Новое", actor="оператор")
    await hub_under_test.spaces.update(slug, timezone="Asia/Tokyo", actor="оператор")
    page = await updated.admin.event_page(filters=EventFilters(type="space.updated"))
    assert [item.data["changed_fields"] for item in page.items] == [["timezone"], ["title", "timezone"]]
    assert (await (await hub_under_test.spaces.get(slug)).ref()).timezone == "Asia/Tokyo"


@pytest.mark.parametrize(
    "options",
    [
        {"timezone": "Mars/Olympus"},
        {"timezone": ""},
        {"title": "   "},
        {"title": "x" * 201},
        {"title": "Новое", "actor": " "},
        {"title": "Новое", "reason": ""},
    ],
)
async def test_spaces_update_rejects_bad_values(hub_under_test: IdentityHub, options: dict[str, Any]) -> None:
    slug = _slug()
    await hub_under_test.spaces.create(slug, "Старое")

    with pytest.raises(ValidationFailed):
        await hub_under_test.spaces.update(slug, **({"actor": "оператор"} | options))

    assert (await (await hub_under_test.spaces.get(slug)).ref()).title == "Старое"


async def test_spaces_update_of_missing_space_is_not_found(hub_under_test: IdentityHub) -> None:
    with pytest.raises(NotFound):
        await hub_under_test.spaces.update(_slug(), title="Нет", actor="оператор")
