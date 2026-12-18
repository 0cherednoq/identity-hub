"""Единый статус аккаунта: список, карточка, фильтр и числа считают его одинаково."""

from __future__ import annotations

from uuid import uuid4

import pytest

from identity_hub import AccountStatus, SpaceHandle, ValidationFailed
from identity_hub.read.search import AccountSearchOptions
from identity_hub.store.base import NewIdentity

pytestmark = pytest.mark.conformance

# lifecycle, standing, auth, availability → статус; порядок проверки виден на пересечениях.
_CASES = [
    ("retired", "banned", "no_session", "cooling", AccountStatus.RETIRED),
    ("ready", "banned", "authenticated", "available", AccountStatus.BANNED),
    ("ready", "frozen", "authenticated", "available", AccountStatus.BANNED),
    ("provisioning", "appealing", "session_invalid", "paused", AccountStatus.BANNED),
    ("ready", "deleted", "authenticated", "available", AccountStatus.BANNED),
    ("ready", "good", "no_session", "available", AccountStatus.NEEDS_LOGIN),
    ("ready", "limited", "challenge", "cooling", AccountStatus.NEEDS_LOGIN),
    ("provisioning", "good", "authenticated", "available", AccountStatus.PAUSED),
    ("ready", "good", "authenticated", "cooling", AccountStatus.PAUSED),
    ("ready", "good", "authenticated", "quarantined", AccountStatus.PAUSED),
    ("ready", "good", "authenticated", "available", AccountStatus.WORKING),
    ("ready", "limited", "authenticated", "available", AccountStatus.WORKING),
]


async def test_status_is_the_same_in_list_card_filter_and_facets(space: SpaceHandle) -> None:
    expected = {}
    async with space._tx() as tx:
        for index, (lifecycle, standing, auth, availability, status) in enumerate(_CASES):
            row = NewIdentity(
                id=uuid4(),
                service="fake_tg",
                external_ref=f"status-{index}",
                lifecycle=lifecycle,
                standing=standing,
                auth_state=auth,
                tags=[],
                attributes={},
                profile={},
                labels={},
                note=None,
                search_text=f"status-{index}",
            )
            assert await tx.insert_identity(row)
            assert await tx.update_identity(row.id, {"availability": availability})
            expected[row.id] = status

    page = await space.admin.account_page(limit=100)
    assert {item.id: item.account_status for item in page.items} == expected
    for identity_id, status in expected.items():
        assert (await space.identities.card(identity_id)).account_status is status

    facets = await space.admin.account_facets(blocks=["account_status"])
    assert facets.blocks is not None
    counts = {status.value: list(expected.values()).count(status) for status in AccountStatus}
    assert facets.blocks["account_status"] == counts

    for status in AccountStatus:
        options = AccountSearchOptions(account_status=frozenset({status.value}))
        selected = await space.admin.account_page(options=options, limit=100)
        assert {item.id for item in selected.items} == {
            key for key, value in expected.items() if value is status
        }
        assert selected.total == counts[status.value]
    # Выбранный статус сужает остальные блоки, а свой блок считается без него.
    options = AccountSearchOptions(account_status=frozenset({"banned", "paused"}))
    narrowed = await space.admin.account_facets(options=options, blocks=["account_status", "lifecycle"])
    assert narrowed.total == counts["banned"] + counts["paused"]
    assert narrowed.blocks is not None and narrowed.blocks["account_status"] == counts
    assert sum(narrowed.blocks["lifecycle"].values()) == narrowed.total

    view = await space.admin.account_view_options("fake_tg")
    assert view.blocks["account_status"] is True and "account_status" in view.default_blocks
    column = next(field for field in view.columns if field.key == "account_status")
    assert column.kind == "enum" and set(column.choices) == {status.value for status in AccountStatus}


async def test_unknown_status_filter_is_rejected(space: SpaceHandle) -> None:
    with pytest.raises(ValidationFailed, match="account_status"):
        await space.admin.account_page(options=AccountSearchOptions(account_status=frozenset({"ready"})))
