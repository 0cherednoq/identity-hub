"""Отвязка по статусу с отдыхом прокси и параллельная выдача нового аккаунта."""

import asyncio

import pytest

from identity_hub import (
    ChangeSource,
    Lease,
    LeaseUnavailable,
    Observation,
    ProxyAccountStatusRules,
    ProxyAfterUnbindRule,
    ProxyRules,
    SpaceHandle,
)
from identity_hub.postgres.store import PgTx
from tests.fixtures.api import register

pytestmark = pytest.mark.pg


async def test_rest_after_ban_and_parallel_lease_keep_consistent_pairs(
    space: SpaceHandle, monkeypatch: pytest.MonkeyPatch
) -> None:
    await space.proxies.create_group("g", title="Группа")
    proxy = await space.proxies.create("http://shared.example:80", group="g", max_identities=None)
    await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(
            groups=("g",),
            account_status=ProxyAccountStatusRules(banned="unbind"),
            after_unbind=ProxyAfterUnbindRule(action="rest", rest_hours=1),
        ),
        revision=0,
        actor="test",
    )
    banned, newcomer = [
        (
            await register(
                space, service="fake_tg", external_ref=ref, lifecycle="ready", session={"auth_key": "k"}
            )
        ).identity_id
        for ref in ("banned", "newcomer")
    ]
    pool = space.pools.define("pool", service="fake_tg")
    async with pool.lease(among=[banned]) as lease:
        assert lease.proxy_id == proxy.id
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
        _, leased = await asyncio.gather(
            space.identities.observe(
                banned, Observation("standing", None, "banned"), actor="checker", source=ChangeSource.PROBE
            ),
            pool.acquire(among=[newcomer]),
            return_exceptions=True,
        )
    assert len(arrived) == 2
    assert isinstance(leased, Lease | LeaseUnavailable), leased
    rested = await space.proxies.get(proxy.id)
    assert rested.resting_until is not None
    async with space._tx() as tx:
        holders = {row.identity_id for row in await tx.proxy_bindings(proxy_id=proxy.id)}
    assert holders == ({newcomer} if isinstance(leased, Lease) else set())
    if isinstance(leased, Lease):
        await leased.release()
