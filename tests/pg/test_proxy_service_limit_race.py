"""Конкурентный захват одного места сервиса на общем прокси."""

import asyncio

import pytest

from identity_hub import Lease, LeaseUnavailable, ProxyAssignmentRule, ProxyRules, SpaceHandle
from identity_hub.postgres.store import PgTx
from tests.fixtures.api import register

pytestmark = pytest.mark.pg


@pytest.mark.parametrize("managed", [False, True])
async def test_parallel_leases_recheck_service_limit_under_proxy_lock(
    space: SpaceHandle, monkeypatch: pytest.MonkeyPatch, managed: bool
) -> None:
    proxy = await space.proxies.create("http://shared.example:80", group="g", max_identities=None)
    if managed:
        await space.proxies.configure_group(
            "g", capacity_accounting="allocations", actor="test", reason="ledger"
        )
    await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(groups=("g",), assignment=ProxyAssignmentRule(mode="one_to_one")),
        revision=0,
        actor="test",
    )
    accounts = [
        (
            await register(
                space, service="fake_tg", external_ref=ref, lifecycle="ready", session={"auth_key": "k"}
            )
        ).identity_id
        for ref in ("a", "b")
    ]
    pool = space.pools.define("pool", service="fake_tg")
    original = PgTx.proxy_lock_rows
    arrived = set()
    ready = asyncio.Event()

    async def lock(tx, ids):
        task = asyncio.current_task()
        if task not in arrived and proxy.id in ids:
            arrived.add(task)
            if len(arrived) == 2:
                ready.set()
            await ready.wait()
        await original(tx, ids)

    monkeypatch.setattr(PgTx, "proxy_lock_rows", lock)
    async with asyncio.timeout(10):
        results = await asyncio.gather(
            *(pool.acquire(among=[identity]) for identity in accounts), return_exceptions=True
        )
    leases = [result for result in results if isinstance(result, Lease)]
    assert len(arrived) == 2
    assert len(leases) == 1 and sum(isinstance(result, LeaseUnavailable) for result in results) == 1, results
    assert (await space.proxies.list(group="g")).items[0].bound_count == 1
    await leases[0].release()
