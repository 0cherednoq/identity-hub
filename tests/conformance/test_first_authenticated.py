"""First known default auth belongs to the account, independent of its journal."""

from datetime import timedelta

import pytest

from identity_hub import AuthState, IdentityCreate, Override
from identity_hub.clock import FakeClock
from identity_hub.domain.regions import Command
from identity_hub.state import apply_region_change

pytestmark = pytest.mark.conformance


def _spec(name, **kwargs):
    return IdentityCreate(service="fake_tg", external_ref=name, **kwargs)


async def test_authenticated_creation_and_bulk(space):
    first = await space.identities.create(_spec("first", session={"auth_key": "a"}), actor="test")
    assert first.first_authenticated_at == first.created_at
    created = await space.identities.create_many(
        [_spec("second", auth=AuthState.AUTHENTICATED), _spec("empty")], actor="test"
    )
    second, empty = created.created
    assert second.first_authenticated_at == second.created_at
    assert empty.first_authenticated_at is None


async def test_rolled_back_auth_does_not_set_date(space):
    account = await space.identities.create(_spec("rolled-back"), actor="test")
    async with space._tx(own=True) as tx:
        with pytest.raises(RuntimeError, match="cancel"):
            async with tx.savepoint():
                await apply_region_change(
                    space, tx, account.id, "auth", "default", Command(AuthState.AUTHENTICATED, actor="test")
                )
                assert (await tx.get_identity(account.id)).first_authenticated_at is not None
                raise RuntimeError("cancel")
    current = await space.identities.get(account.id)
    assert current.auth == account.auth
    assert current.revision == account.revision
    assert current.first_authenticated_at is None


async def test_first_auth_survives_loss_and_retention(space, hub_under_test):
    identity = await space.identities.create(_spec("single"), actor="test")
    assert identity.first_authenticated_at is None

    async def change(state, slot="default"):
        if isinstance(hub_under_test.clock, FakeClock):
            hub_under_test.clock.advance(timedelta(hours=1))
        await space.identities.override(identity.id, Override("auth", slot, state, "test", "test"))
        return await space.identities.get(identity.id)

    other = await change("authenticated", "backup")
    assert other.first_authenticated_at is None
    first = await change("authenticated")
    assert first.first_authenticated_at is not None
    assert first.first_authenticated_at == first.updated_at
    lost = await change("session_invalid")
    assert lost.first_authenticated_at == first.first_authenticated_at
    again = await change("authenticated")
    assert again.first_authenticated_at == first.first_authenticated_at
    counts = await hub_under_test._store.cleanup_maintenance(
        {"events": -timedelta(days=1)}, frozenset({"events"}), batch_size=1
    )
    assert counts["events"] > 0
    assert (await space.identities.get(identity.id)).first_authenticated_at == first.first_authenticated_at
