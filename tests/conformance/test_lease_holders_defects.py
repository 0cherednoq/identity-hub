"""LH0.2: дефект 1 прежнего `SHARED` — брошенную аренду никто не закрывал.

План `docs/plan/LEASE-HOLDERS-PLAN.md`, раздел 2. Исправлен в `LH1.2`: строка `ih_leases` есть у
любой аренды, и уборка закрывает её при любом лимите держателей.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from tests.fixtures.services import FAKE_TG

from identity_hub import IdentityCreate, IdentityHub, SpaceHandle
from identity_hub.clock import FakeClock

pytestmark = pytest.mark.conformance

MANY_HOLDERS = replace(FAKE_TG, name="fake_many", max_holders=None)


async def _let_expire(hub: IdentityHub) -> None:
    """Воркер упал: время идёт, heartbeat нет."""
    if isinstance(hub.clock, FakeClock):
        hub.clock.advance(1)
    else:
        await asyncio.sleep(0.5)


async def test_abandoned_lease_of_many_holders_service_is_closed_by_cleanup(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """Дефект 1 (`LH-I7`, `LH-R12`): аренда упавшего воркера закрывается уборкой при любом лимите."""
    hub_under_test.register_service(MANY_HOLDERS)
    await hub_under_test.start()  # строка сервиса в БД
    await space.identities.create(
        IdentityCreate(
            service=MANY_HOLDERS.name, external_ref="box", lifecycle="ready", session={"auth_key": "k"}
        ),
        actor="test",
    )
    pool = space.pools.define(
        "short",
        service=MANY_HOLDERS.name,
        holder="worker-1",
        ttl=timedelta(seconds=0.3),
        heartbeat=timedelta(seconds=0.1),
        safety_margin=timedelta(seconds=0.1),
    )
    abandoned = await pool.acquire()  # release() не будет: воркер упал
    await _let_expire(hub_under_test)

    report = await hub_under_test.maintenance.run_all()

    assert report.counts["leases"] == 1
    (history,) = await space.admin.lease_history(abandoned.identity_id)
    assert history.end_reason == "expired" and history.released_at is not None
