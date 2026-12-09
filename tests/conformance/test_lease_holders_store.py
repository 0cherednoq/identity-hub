"""LH1.2: строка аренды на держателя — контракт Store для любого лимита (`D-354`, `D-355`).

Инварианты плана `LEASE-HOLDERS-PLAN.md`: `LH-I1`–`LH-I5`, `LH-I7`, `LH-I10`.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest

from identity_hub import IdentityCreate, IdentityHub, SpaceHandle
from identity_hub.clock import FakeClock
from identity_hub.enums import LeaseUnavailableReason
from identity_hub.errors import LeaseOwnershipLost, LeaseUnavailable
from identity_hub.store.base import LeaseCounters, LeaseFence, LeaseRow

pytestmark = pytest.mark.conformance

TTL = 30.0
SHORT = 0.3


async def _account(space: SpaceHandle) -> UUID:
    created = await space.identities.create(
        IdentityCreate(service="fake_tg", external_ref="box", lifecycle="ready", session={"auth_key": "k"}),
        actor="test",
    )
    return created.id


async def _acquire(
    space: SpaceHandle, identity_id: UUID, *, max_holders: int | None, ttl: float = TTL, holder: str = "w"
) -> tuple[LeaseRow, tuple[LeaseRow, ...]]:
    async with space._tx(own=True) as tx:
        identity = await tx.get_identity(identity_id)
        assert identity is not None
        return await tx.acquire_lease(
            identity,
            pool="p",
            holder=holder,
            ttl_seconds=ttl,
            idempotency_key=None,
            max_holders=max_holders,
        )


def _fence(lease: LeaseRow) -> LeaseFence:
    return LeaseFence(lease.identity_id, lease.lease_id, lease.token, lease.fencing)


async def _owns(space: SpaceHandle, lease: LeaseRow) -> bool:
    async with space._tx(own=True) as tx:
        try:
            await tx.check_fence(_fence(lease))
        except LeaseOwnershipLost:
            return False
        return True


async def _history(space: SpaceHandle, lease: LeaseRow) -> Any:
    rows = await space.admin.lease_history(lease.identity_id)
    return next(row for row in rows if row.lease_id == lease.lease_id)


async def _pass(hub: IdentityHub, seconds: float) -> None:
    if isinstance(hub.clock, FakeClock):
        hub.clock.advance(seconds)
    else:
        await asyncio.sleep(seconds)


async def test_every_holder_has_a_row_and_shares_the_fencing(space: SpaceHandle) -> None:
    """`LH-I1`, `LH-I4`: строка у каждой аренды; неэксклюзивные номер аккаунта не увеличивают."""
    identity_id = await _account(space)

    leases = [(await _acquire(space, identity_id, max_holders=None, holder=f"w{n}"))[0] for n in range(3)]

    assert len({lease.lease_id for lease in leases}) == 3
    assert {lease.fencing for lease in leases} == {0}
    assert not any(lease.exclusive for lease in leases)
    async with space._tx(own=True) as tx:
        live = await tx.live_leases(identity_id)
        assert [row.lease_id for row in live] == [lease.lease_id for lease in leases]  # старейшая первой
        assert await tx.current_lease(identity_id) == live[0]
        assert await tx.current_fencing(identity_id) == 0
    assert all([await _owns(space, lease) for lease in leases])


async def test_service_limit_is_enforced(space: SpaceHandle) -> None:
    """`LH-I2`: число живых аренд аккаунта не превышает лимит сервиса."""
    identity_id = await _account(space)
    first, _ = await _acquire(space, identity_id, max_holders=2)
    await _acquire(space, identity_id, max_holders=2)

    with pytest.raises(LeaseUnavailable) as refused:
        await _acquire(space, identity_id, max_holders=2)
    assert refused.value.reason is LeaseUnavailableReason.BUSY

    async with space._tx(own=True) as tx:
        assert await tx.release_lease(first, "released", LeaseCounters.empty()) == "released"
    third, _ = await _acquire(space, identity_id, max_holders=2)  # место освободилось сразу
    assert await _owns(space, third)


async def test_exclusive_lease_does_not_coexist_with_any_other(space: SpaceHandle) -> None:
    """`LH-I3`, `LH-R05`: смена лимита на лету не подселяет держателей к эксклюзивной аренде и наоборот."""
    identity_id = await _account(space)
    sole, _ = await _acquire(space, identity_id, max_holders=1)
    assert sole.exclusive and sole.fencing == 1

    with pytest.raises(LeaseUnavailable):
        await _acquire(space, identity_id, max_holders=None)  # лимит сняли при живой эксклюзивной

    async with space._tx(own=True) as tx:
        await tx.release_lease(sole, "released", LeaseCounters.empty())
    many, _ = await _acquire(space, identity_id, max_holders=None)
    assert not many.exclusive and many.fencing == 1  # номер берётся текущий

    with pytest.raises(LeaseUnavailable):
        await _acquire(space, identity_id, max_holders=1)  # лимит вернули при живом держателе
    assert await _owns(space, many)
    async with space._tx(own=True) as tx:
        assert await tx.current_fencing(identity_id) == 1  # отказ в захвате номер не тронул


async def test_expired_row_does_not_occupy_a_place(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    """`LH-I10`: просроченная строка не занимает место, захват закрывает её сам, без уборки."""
    identity_id = await _account(space)
    abandoned, _ = await _acquire(space, identity_id, max_holders=1, ttl=SHORT)
    await _pass(hub_under_test, SHORT + 0.3)

    fresh, reclaimed = await _acquire(space, identity_id, max_holders=1)

    assert [row.lease_id for row in reclaimed] == [abandoned.lease_id]
    assert fresh.fencing == abandoned.fencing + 1
    assert not await _owns(space, abandoned)
    closed = await _history(space, abandoned)
    assert closed.end_reason == "expired" and closed.released_at == abandoned.expires_at
    async with space._tx(own=True) as tx:
        assert [row.lease_id for row in await tx.live_leases(identity_id)] == [fresh.lease_id]


async def test_expired_holders_are_reclaimed_next_to_a_live_one(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """`LH-I10` при нескольких держателях: просроченные уходят, живой сосед остаётся."""
    identity_id = await _account(space)
    gone = [(await _acquire(space, identity_id, max_holders=3, ttl=SHORT))[0] for _ in range(2)]
    alive, _ = await _acquire(space, identity_id, max_holders=3)
    with pytest.raises(LeaseUnavailable):
        await _acquire(space, identity_id, max_holders=3)
    await _pass(hub_under_test, SHORT + 0.3)

    fresh, reclaimed = await _acquire(space, identity_id, max_holders=3)

    assert {row.lease_id for row in reclaimed} == {lease.lease_id for lease in gone}
    assert await _owns(space, alive) and await _owns(space, fresh)
    assert not any([await _owns(space, lease) for lease in gone])
    assert {(await _history(space, lease)).end_reason for lease in gone} == {"expired"}


async def test_ownership_needs_a_live_row(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    """`LH-I5`: владение — строка с неистёкшим сроком; открытая история его не подтверждает."""
    identity_id = await _account(space)
    lease, _ = await _acquire(space, identity_id, max_holders=None, ttl=SHORT)
    assert await _owns(space, lease)

    await _pass(hub_under_test, SHORT + 0.3)

    assert (await _history(space, lease)).released_at is None  # уборки ещё не было
    assert not await _owns(space, lease)
    async with space._tx(own=True) as tx:
        renewal = await tx.extend_lease(lease, TTL, LeaseCounters.empty())
        assert renewal.expires_at is None  # просроченная аренда продлением не оживает
        assert await tx.release_lease(lease, "released", LeaseCounters.empty()) == "expired"
    assert (await _history(space, lease)).end_reason == "expired"


async def test_release_removes_only_its_own_row(space: SpaceHandle) -> None:
    """`LH-I7`: завершение удаляет строку и закрывает историю; соседи продолжают работать."""
    identity_id = await _account(space)
    first, _ = await _acquire(space, identity_id, max_holders=None)
    second, _ = await _acquire(space, identity_id, max_holders=None)

    async with space._tx(own=True) as tx:
        assert await tx.release_lease(first, "released", LeaseCounters.empty()) == "released"
        assert await tx.release_lease(first, "released", LeaseCounters.empty()) == "closed"  # повтор — no-op
        assert [row.lease_id for row in await tx.live_leases(identity_id)] == [second.lease_id]
        renewal = await tx.extend_lease(second, TTL, LeaseCounters.empty())
        assert renewal.expires_at is not None
    assert not await _owns(space, first) and await _owns(space, second)
    assert (await _history(space, first)).end_reason == "released"


async def test_revoking_one_holder_keeps_the_others(space: SpaceHandle) -> None:
    """`LH-I4`, `LH-R13`: отзыв неэксклюзивной аренды номер не меняет и соседей не выбивает."""
    identity_id = await _account(space)
    leases = [(await _acquire(space, identity_id, max_holders=None))[0] for _ in range(3)]
    victim, *others = leases

    async with space._tx(own=True) as tx:
        revoked = await tx.revoke_leases(identity_id, lease_id=victim.lease_id)
        assert [row.lease_id for row in revoked] == [victim.lease_id]
        assert await tx.current_fencing(identity_id) == victim.fencing

    assert not await _owns(space, victim)
    assert all([await _owns(space, lease) for lease in others])
    assert (await _history(space, victim)).end_reason == "revoked"
    async with space._tx(own=True) as tx:
        assert (await tx.extend_lease(victim, TTL, LeaseCounters.empty())).expires_at is None
        assert await tx.release_lease(victim, "released", LeaseCounters.empty()) == "revoked"

    async with space._tx(own=True) as tx:
        assert {row.lease_id for row in await tx.revoke_leases(identity_id)} == {
            lease.lease_id for lease in others
        }
        assert await tx.live_leases(identity_id) == []
        assert await tx.revoke_leases(identity_id) == []


async def test_revoking_an_exclusive_lease_bumps_the_fencing(space: SpaceHandle) -> None:
    """`LH-I4`: отзыв эксклюзивной аренды по-прежнему отсекает её записи номером."""
    identity_id = await _account(space)
    lease, _ = await _acquire(space, identity_id, max_holders=1)

    async with space._tx(own=True) as tx:
        assert [row.lease_id for row in await tx.revoke_leases(identity_id)] == [lease.lease_id]
        assert await tx.current_fencing(identity_id) == lease.fencing + 1
    assert not await _owns(space, lease)
