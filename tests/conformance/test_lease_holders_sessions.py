"""LH2.1: условная запись сессии при нескольких держателях (`D-357`, план, раздел 4.4)."""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest
from tests.fixtures.services import FAKE_TG, TgSession

from identity_hub import IdentityCreate, IdentityHub, SpaceHandle
from identity_hub.errors import RevisionConflict, ValidationFailed

pytestmark = pytest.mark.conformance

MANY = replace(FAKE_TG, name="fake_many_sessions", max_holders=None, session_slots={"extra": TgSession})


async def _account(hub: IdentityHub, space: SpaceHandle, service: str = MANY.name) -> UUID:
    hub.register_service(MANY)
    await hub.start()  # строка сервиса в БД
    created = await space.identities.create(
        IdentityCreate(service=service, external_ref="box", lifecycle="ready", session={"auth_key": "s0"}),
        actor="test",
    )
    return created.id


def _key(session: object) -> str:
    assert isinstance(session, TgSession)
    return session.auth_key.get_secret_value()


async def test_blind_write_is_refused_among_many_holders(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    await _account(hub_under_test, space)
    lease = await space.pools.define("mail", service=MANY.name).acquire()

    with pytest.raises(ValidationFailed, match="expected_revision"):
        await lease.save_session({"auth_key": "blind"})

    assert _key(await lease.session()) == "s0"
    await lease.release()


async def test_write_follows_the_revision_the_lease_has_read(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """Правило 4.4: запись идёт от прочитанной ревизии и от ревизии собственной записи."""
    await _account(hub_under_test, space)
    lease = await space.pools.define("mail", service=MANY.name).acquire()

    session, revision = await lease.session_with_revision()
    assert (_key(session), revision) == ("s0", 1)
    await lease.save_session({"auth_key": "s1"})
    await lease.save_session({"auth_key": "s2"})  # вторая запись — от ревизии первой, без чтения

    assert await lease.session_with_revision() == (TgSession(auth_key="s2"), 3)
    await lease.release()


async def test_stale_holder_gets_a_conflict_and_recovers_by_reading(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """`LH-R10` без гонки: из двух держателей с одной прочитанной ревизией пишет один."""
    await _account(hub_under_test, space)
    pool = space.pools.define("mail", service=MANY.name)
    first, second = await pool.acquire(), await pool.acquire()
    await first.session()
    await second.session()

    await first.save_session({"auth_key": "first"})
    with pytest.raises(RevisionConflict) as conflict:
        await second.save_session({"auth_key": "second"})
    assert (conflict.value.expected_version, conflict.value.actual_version) == (1, 2)

    assert _key(await second.session()) == "first"  # слот обновил сосед: перечитать и решить заново
    await second.save_session({"auth_key": "second"})
    assert _key(await first.session()) == "second"
    await first.release()
    await second.release()


async def test_zero_means_create_only(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    """`LH-R11` без гонки: `expected_revision=0` создаёт запись и не перезаписывает существующую."""
    await _account(hub_under_test, space)
    pool = space.pools.define("mail", service=MANY.name)
    first, second = await pool.acquire(), await pool.acquire()
    assert await first.session_with_revision("extra") == (None, 0)

    await first.save_session({"auth_key": "created"}, "extra", expected_revision=0)
    with pytest.raises(RevisionConflict):
        await second.save_session({"auth_key": "again"}, "extra", expected_revision=0)

    assert _key(await second.session("extra")) == "created"
    await first.release()
    await second.release()


async def test_unread_empty_slot_still_needs_an_explicit_revision(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    await _account(hub_under_test, space)
    lease = await space.pools.define("mail", service=MANY.name).acquire()

    with pytest.raises(ValidationFailed, match="expected_revision"):
        await lease.save_session({"auth_key": "blind"}, "extra")
    assert await lease.session("extra") is None  # чтение пустого слота запоминает ревизию 0
    await lease.save_session({"auth_key": "created"}, "extra")

    assert _key(await lease.session("extra")) == "created"
    await lease.release()


async def test_exclusive_lease_writes_without_reading(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """Эксклюзивная аренда сохраняет прежнее поведение: соседей нет, ревизия не сверяется."""
    await _account(hub_under_test, space, service="fake_tg")
    lease = await space.pools.define("solo", service="fake_tg").acquire()
    assert lease.exclusive

    await lease.save_session({"auth_key": "s1"})
    await space.secrets.replace_session(lease.identity_id, {"auth_key": "outside"}, actor="ops")
    await lease.save_session({"auth_key": "s2"})  # запись вне аренды не мешает: условия нет

    with pytest.raises(RevisionConflict):  # явное условие действует при любом лимите
        await lease.save_session({"auth_key": "s3"}, expected_revision=1)
    assert _key(await lease.session()) == "s2"
    await lease.release()


async def test_replace_session_outside_a_lease_can_be_conditional(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    identity_id = await _account(hub_under_test, space)

    await space.secrets.replace_session(
        identity_id, {"auth_key": "s1"}, actor="ops", expected_session_revision=1
    )
    with pytest.raises(RevisionConflict):
        await space.secrets.replace_session(
            identity_id, {"auth_key": "stale"}, actor="ops", expected_session_revision=1
        )
    await space.secrets.replace_session(
        identity_id, {"auth_key": "first"}, actor="ops", slot="extra", expected_session_revision=0
    )
    with pytest.raises(RevisionConflict):
        await space.secrets.replace_session(
            identity_id, {"auth_key": "second"}, actor="ops", slot="extra", expected_session_revision=0
        )

    lease = await space.pools.define("mail", service=MANY.name).acquire()
    assert _key(await lease.session()) == "s1"
    assert _key(await lease.session("extra")) == "first"
    await lease.release()
