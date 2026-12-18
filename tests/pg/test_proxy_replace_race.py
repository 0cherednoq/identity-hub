"""«Заменить сейчас» и выдача одновременно занимают последнее место сервиса на прокси."""

import asyncio

import pytest

from identity_hub import (
    Lease,
    LeaseUnavailable,
    ProxyAssignmentRule,
    ProxyReplacement,
    ProxyRules,
    ProxyStatus,
    SpaceHandle,
)
from identity_hub.postgres.store import PgTx
from tests.fixtures.api import register

pytestmark = pytest.mark.pg


@pytest.mark.parametrize("managed", [False, True])
async def test_replace_down_and_lease_do_not_overfill_proxy(
    space: SpaceHandle, monkeypatch: pytest.MonkeyPatch, managed: bool
) -> None:
    if managed:
        await space.proxies.create_group("g", title="Группа")
    down = await space.proxies.create("http://down.example:80", group="g", max_identities=None)
    stuck, newcomer = [
        (
            await register(
                space, service="fake_tg", external_ref=ref, lifecycle="ready", session={"auth_key": "k"}
            )
        ).identity_id
        for ref in ("stuck", "newcomer")
    ]
    await space.proxies.rebind(stuck, down.id, reason="начало", actor="test")
    await space.proxies.override(down.id, ProxyStatus.DEAD, reason="не отвечает", actor="test")
    await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(groups=("g",), assignment=ProxyAssignmentRule(mode="one_to_one")),
        revision=0,
        actor="test",
    )
    spare = await space.proxies.create("http://spare.example:80", group="g", max_identities=None)
    pool = space.pools.define("pool", service="fake_tg")
    original = PgTx.proxy_lock_rows
    arrived = set()
    ready = asyncio.Event()

    async def lock(tx, ids):
        task = asyncio.current_task()
        if task not in arrived and spare.id in ids:
            arrived.add(task)
            if len(arrived) == 2:
                ready.set()
            await ready.wait()
        await original(tx, ids)

    monkeypatch.setattr(PgTx, "proxy_lock_rows", lock)
    async with asyncio.timeout(10):
        replaced, leased = await asyncio.gather(
            space.proxies.replace_down("fake_tg", actor="admin"),
            pool.acquire(among=[newcomer]),
            return_exceptions=True,
        )
    assert len(arrived) == 2
    assert isinstance(replaced, ProxyReplacement), replaced
    assert isinstance(leased, Lease | LeaseUnavailable), leased
    assert replaced.replaced + isinstance(leased, Lease) == 1
    async with space._tx() as tx:
        holders = {row.identity_id for row in await tx.proxy_bindings(proxy_id=spare.id)}
        if managed:
            holders |= {row.identity_id for row in await tx.proxy_allocations(proxy_id=spare.id)}
    assert len(holders) == 1
    if isinstance(leased, Lease):
        await leased.release()
