"""Контракт хранилища журнала полей."""

from decimal import Decimal

import pytest
from tests.fixtures.api import register

from identity_hub import SpaceHandle
from identity_hub.domain.field_changes import FieldChange

pytestmark = pytest.mark.conformance


async def test_field_change_store(space: SpaceHandle) -> None:
    identity = await register(space, service="fake_tg", external_ref="+123")
    identity_id = identity.identity_id
    field = "data.farm.wallet.coins"
    text_field = "data.farm.wallet.label"
    async with space._tx() as tx:
        await tx.lock_identities([identity_id])
        assert await tx.lock_data(identity_id, "farm.wallet") is None
        assert await tx.save_data(identity_id, "farm.wallet", {"coins": 5}, 1, None) == 1
        assert (await tx.lock_data(identity_id, "farm.wallet")).data == {"coins": 5}
        assert await tx.fields_with_history(identity_id, [field]) == set()
        await tx.insert_field_changes(
            identity_id,
            "fake_tg",
            [
                FieldChange(field=field, kind="initial", new_num=Decimal("0"), actor="test"),
                FieldChange(
                    field=field,
                    kind="change",
                    old_num=Decimal("0"),
                    new_num=Decimal("5"),
                    delta=Decimal("5"),
                    actor="test",
                ),
                FieldChange(field=text_field, kind="initial", new_text="метка", actor="test"),
            ],
        )
        assert await tx.fields_with_history(identity_id, [field, text_field, "absent"]) == {field, text_field}
        rows = await tx.list_field_changes(identity_id, field)
        assert [r.kind for r in rows] == ["change", "initial"]
        assert rows[0].delta == Decimal("5")
        assert rows[0].id > rows[1].id
    other = await space.hub.spaces.ensure("other-fields")
    async with other._tx() as tx:
        assert await tx.list_field_changes(identity_id, field) == []
        assert await tx.fields_with_history(identity_id, [field]) == set()
    await space.identities.delete(identity_id, actor="test")
    async with space._tx() as tx:
        assert len(await tx.list_field_changes(identity_id, field)) == 2
        assert await tx.list_field_changes(identity_id, text_field) == []
