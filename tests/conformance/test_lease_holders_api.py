"""LH1.4: публичный API лимита держателей (`D-354`, `D-355`, план `LEASE-HOLDERS-PLAN.md`, раздел 4)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from tests.fixtures.services import FAKE_TG

from identity_hub import IdentityCreate, IdentityHub, SpaceHandle
from identity_hub.errors import IdempotencyConflict, LeaseLost, ValidationFailed
from identity_hub.read.events import EventFilters

pytestmark = pytest.mark.conformance

UNLIMITED = replace(FAKE_TG, name="fake_many_api", max_holders=None)


async def _account(hub: IdentityHub, space: SpaceHandle) -> UUID:
    hub.register_service(UNLIMITED)
    await hub.start()  # строка сервиса в БД
    created = await space.identities.create(
        IdentityCreate(
            service=UNLIMITED.name, external_ref="box", lifecycle="ready", session={"auth_key": "k"}
        ),
        actor="test",
    )
    return created.id


async def _events(space: SpaceHandle, type_: str) -> list[Any]:
    page = await space.admin.event_page(filters=EventFilters(type=type_, include_journal=True))
    return list(page.items)


def test_removed_names_are_gone() -> None:
    """Прежний переключатель режима удалён без периода совместимости (D-363)."""
    import identity_hub
    import identity_hub.service as service_module
    from identity_hub.pool import Pool

    assert not hasattr(identity_hub, "LeaseMode") and not hasattr(service_module, "LeaseMode")
    assert not hasattr(Pool, "shared")
    with pytest.raises(TypeError, match="lease_mode"):
        replace(FAKE_TG, name="old", lease_mode="shared")  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "options",
    [{"reserve": 1}, {"priority": 5}, {"yield_grace": timedelta(seconds=5)}],
    ids=["reserve", "priority", "yield_grace"],
)
async def test_contention_options_need_a_single_holder(
    hub_under_test: IdentityHub, space: SpaceHandle, options: dict[str, Any]
) -> None:
    await _account(hub_under_test, space)
    with pytest.raises(ValidationFailed, match="max_holders=1"):
        space.pools.define("mail", service=UNLIMITED.name, **options)
    space.pools.define("solo", service="fake_tg", **options)  # при одном держателе — как раньше


async def test_keep_free_and_priority_per_acquire_need_a_single_holder(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    await _account(hub_under_test, space)
    pool = space.pools.define("mail", service=UNLIMITED.name)
    with pytest.raises(ValidationFailed, match="max_holders=1"):
        await pool.acquire(keep_free=1)
    with pytest.raises(ValidationFailed, match="max_holders=1"):
        await pool.acquire(priority=3)


async def test_idempotency_key_returns_the_same_lease_among_many_holders(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """`LH-R16`: ключ работает при любом лимите; чужой держатель получает `IdempotencyConflict`."""
    await _account(hub_under_test, space)
    pool = space.pools.define("mail", service=UNLIMITED.name, holder="worker-1")
    other = await pool.acquire()

    first = await pool.acquire(idempotency_key="job:1")
    again = await pool.acquire(idempotency_key="job:1")

    assert again.lease_id == first.lease_id != other.lease_id
    assert first.fencing == other.fencing
    stranger = space.pools.define("mail", service=UNLIMITED.name, holder="worker-2")
    with pytest.raises(IdempotencyConflict):
        await stranger.acquire(idempotency_key="job:1")
    await first.release()
    renewed = await pool.acquire(idempotency_key="job:1")  # прежняя аренда завершена — новая
    assert renewed.lease_id != first.lease_id
    await renewed.release()
    await other.release()


async def test_revoking_one_lease_leaves_the_other_holders_working(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """`LH-R13`: `pools.revoke_lease` снимает одну аренду, остальные пишут сессию и ведут операции."""
    identity_id = await _account(hub_under_test, space)
    pool = space.pools.define("mail", service=UNLIMITED.name)
    victim, kept, another = await pool.acquire(), await pool.acquire(), await pool.acquire()

    assert await space.pools.revoke_lease(victim.lease_id, actor="ops", reason="stuck") is True

    with pytest.raises(LeaseLost):
        async with victim.operation("probe"):
            pass
    for lease in (kept, another):
        async with lease.operation("probe"):
            pass
        await lease.session()  # запись слота держателем из нескольких идёт от прочитанной ревизии
        await lease.save_session({"auth_key": "next"})
    (revoked,) = await _events(space, "lease.revoked")
    assert revoked.lease_id == victim.lease_id and revoked.data["reason"] == "stuck"
    assert await space.pools.revoke_lease(victim.lease_id, actor="ops", reason="again") is False
    assert await space.pools.revoke_lease(uuid4(), actor="ops", reason="unknown") is False

    assert await space.pools.revoke(identity_id, actor="ops", reason="all") is True
    for lease in (kept, another):
        with pytest.raises(LeaseLost):
            await lease.save_session({"auth_key": "late"})
    assert len(await _events(space, "lease.revoked")) == 3
    assert await space.pools.revoke(identity_id, actor="ops", reason="none") is False


async def test_revoke_lease_requires_a_reason(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    await _account(hub_under_test, space)
    lease = await space.pools.define("mail", service=UNLIMITED.name).acquire()
    with pytest.raises(ValidationFailed):
        await space.pools.revoke_lease(lease.lease_id, actor="ops", reason="")
    await lease.release()


async def test_acquired_event_carries_the_lease_class(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    await _account(hub_under_test, space)
    await space.identities.create(
        IdentityCreate(service="fake_tg", external_ref="solo", lifecycle="ready", session={"auth_key": "k"}),
        actor="test",
    )
    many = await space.pools.define("mail", service=UNLIMITED.name).acquire()
    solo = await space.pools.define("solo", service="fake_tg").acquire()

    by_lease = {event.lease_id: event.data for event in await _events(space, "lease.acquired")}

    assert by_lease[many.lease_id]["exclusive"] is False and "shared" not in by_lease[many.lease_id]
    assert by_lease[solo.lease_id]["exclusive"] is True and "shared" not in by_lease[solo.lease_id]
    await many.release()
    await solo.release()
