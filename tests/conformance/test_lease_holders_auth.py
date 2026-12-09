"""LH2.2: операции auth под арендой вызывающего (план `LEASE-HOLDERS-PLAN.md`, раздел 4.5).

Цепочка «принять один из слотов, затем сверить» идёт под одной арендой: вложенного захвата нет,
поэтому она работает при любом лимите держателей сервиса.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from identity_hub import (
    AuthState,
    IdentityCreate,
    IdentityHub,
    LeaseLost,
    LeaseUnavailable,
    ProbeContext,
    ProbeResult,
    Service,
    SessionAdoptionOutcome,
    SessionVerificationOutcome,
    SpaceHandle,
)

pytestmark = pytest.mark.conformance


class Session(BaseModel):
    token: str


class SlotProbe:
    """Вердикт по значению сессии: рабочая только та, чей токен в `alive`."""

    def __init__(self, alive: set[str]) -> None:
        self.alive = alive
        self.calls: list[str] = []

    async def auth(self, ctx: ProbeContext) -> ProbeResult | None:
        value = await ctx.session()
        self.calls.append(ctx.session_slot)
        token = value.token if isinstance(value, Session) else None
        return ProbeResult(AuthState.AUTHENTICATED if token in self.alive else AuthState.SESSION_INVALID)


async def _setup(
    hub: IdentityHub, space: SpaceHandle, name: str, max_holders: int | None
) -> tuple[SlotProbe, Any]:
    probe = SlotProbe({"good"})
    hub.register_service(Service(name, name, session=Session, probes=probe, max_holders=max_holders))
    await hub.start()
    created = await space.identities.create(
        IdentityCreate(
            service=name,
            external_ref=f"{name}-1",
            lifecycle="provisioning",
            sessions={"cookie-1": {"token": "dead"}, "cookie-2": {"token": "good"}},
        ),
        actor="test",
    )
    return probe, created


@pytest.mark.parametrize("max_holders", [1, None], ids=["single-holder", "many-holders"])
async def test_slot_chain_runs_under_one_lease(
    hub_under_test: IdentityHub, space: SpaceHandle, max_holders: int | None
) -> None:
    name = f"lh_chain_{'one' if max_holders == 1 else 'many'}"
    probe, created = await _setup(hub_under_test, space, name, max_holders)
    checks = space.pools.define("checker-check", service=name, max_holders=1, purpose="check")

    async with checks.lease(for_operation="probe", among=[created.id]) as lease:
        rejected = await lease.adopt_session("cookie-1", activate=True)
        adopted = await lease.adopt_session("cookie-2", activate=True)
        verified = await lease.verify_session()

        with pytest.raises(LeaseUnavailable):  # вторая проверка того же аккаунта не начинается
            await checks.acquire(for_operation="probe", among=[created.id])

    assert rejected.outcome is SessionAdoptionOutcome.INVALID
    assert adopted.outcome is SessionAdoptionOutcome.ADOPTED
    assert (adopted.auth, adopted.lifecycle) == (AuthState.AUTHENTICATED, "ready")
    assert verified.outcome is SessionVerificationOutcome.VALID
    assert probe.calls == ["cookie-1", "cookie-2", "default"]
    identity = await space.identities.get(created.id)
    assert (identity.auth, identity.lifecycle) == (AuthState.AUTHENTICATED, "ready")
    async with space._tx(own=True) as tx:
        assert await tx.live_leases(created.id) == []  # аренду отпустил вызывающий, один раз
        default = await tx.session_history(created.id, "default")
    assert [row.status for row in default] == ["active"]


async def test_chain_does_not_disturb_another_holder(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    """При лимите сервиса `None` проверка идёт рядом с другим держателем и не снимает его аренду."""
    probe, created = await _setup(hub_under_test, space, "lh_chain_neighbour", None)
    neighbour = await space.pools.define("parse", service="lh_chain_neighbour").acquire(
        for_operation="probe", among=[created.id]
    )
    checks = space.pools.define("checker-check", service="lh_chain_neighbour", max_holders=1)

    async with checks.lease(for_operation="probe", among=[created.id]) as lease:
        assert (await lease.adopt_session("cookie-2")).outcome is SessionAdoptionOutcome.ADOPTED

    async with neighbour.operation("probe"):  # сосед по-прежнему владеет своей арендой
        pass
    await neighbour.release()
    assert probe.calls == ["cookie-2"]


async def test_wrappers_still_take_and_release_their_own_lease(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    _probe, created = await _setup(hub_under_test, space, "lh_chain_wrapper", None)

    adopted = await space.auth.adopt_session(created.id, "cookie-2", actor="checker", activate=True)
    verified = await space.auth.verify_session(created.id, actor="checker")

    assert adopted.outcome is SessionAdoptionOutcome.ADOPTED
    assert verified.outcome is SessionVerificationOutcome.VALID
    async with space._tx(own=True) as tx:
        assert await tx.live_leases(created.id) == []


async def test_released_lease_cannot_run_the_chain(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    _probe, created = await _setup(hub_under_test, space, "lh_chain_released", None)
    lease = await space.pools.define("checker-check", service="lh_chain_released", max_holders=1).acquire(
        for_operation="probe", among=[created.id]
    )
    await lease.release()

    with pytest.raises(LeaseLost):
        await lease.adopt_session("cookie-2")
    with pytest.raises(LeaseLost):
        await lease.verify_session("cookie-2")
