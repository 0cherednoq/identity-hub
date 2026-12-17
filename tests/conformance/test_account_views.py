"""Настройки и проекция списка на обоих хранилищах."""

import pytest

from identity_hub import IdentityCreate, SpaceHandle
from identity_hub.domain.query import SearchQuery
from identity_hub.errors import ValidationFailed

pytestmark = pytest.mark.conformance


async def test_account_view_and_projection(space: SpaceHandle) -> None:
    identity = await space.identities.create(
        IdentityCreate(service="fake_tg", external_ref="projection", note="Заметка"),
        actor="тест",
    )
    view = await space.admin.account_view_options("fake_tg")
    assert view.blocks["auth"]
    assert not view.blocks["attention"]
    assert "external_ref" in view.default_columns
    assert "proxy" not in view.default_blocks
    assert all(field.source != "data" for field in view.columns)
    query = SearchQuery(services=frozenset({"fake_tg"}))
    page = await space.admin.account_projection(query, columns=("note", "external_ref"))
    assert page.rows == (
        {
            "id": identity.id,
            "revision": identity.revision,
            "note": "Заметка",
            "external_ref": "projection",
        },
    )
    with pytest.raises(ValidationFailed, match="неизвестные колонки"):
        await space.admin.account_projection(query, columns=("data.extra",))


async def test_account_selection_requires_complete_snapshot(space: SpaceHandle) -> None:
    for ref in ("selection-first", "selection-second"):
        await space.identities.create(IdentityCreate(service="fake_tg", external_ref=ref), actor="тест")
    partial = await space.admin.selection_snapshot("selection-", limit=1)
    assert partial.truncated and len(partial.entries) == 1
    with pytest.raises(ValidationFailed, match="больше 1 аккаунтов"):
        await space.admin.selection_snapshot("selection-", limit=1, require_complete=True)
