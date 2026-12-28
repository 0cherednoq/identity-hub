"""Выбор по порядку групп, фильтрам и независимым лимитам."""

from datetime import timedelta
from uuid import UUID

import pytest
from tests.fixtures.api import register

from identity_hub import (
    ChangeSource,
    LeaseUnavailable,
    Observation,
    ProxyAssignmentRule,
    ProxyBindingPolicy,
    ProxyFilters,
    ProxyPolicy,
    ProxyRules,
    RegionIn,
    SpaceHandle,
)

pytestmark = pytest.mark.conformance


async def _account(space: SpaceHandle, name: str, service: str = "fake_tg") -> UUID:
    result = await register(
        space,
        service=service,
        external_ref=name,
        lifecycle="ready",
        session={"auth_key": "k"} if service == "fake_tg" else {"cookies": {"session": "k"}},
    )
    return result.identity_id


async def test_selects_allowed_filtered_group_before_less_loaded_later_group(space: SpaceHandle) -> None:
    await space.proxies.create_group("denied", title="Чужая группа", access=["fake_exchange"])
    await space.proxies.create_group("preferred", title="Первая группа")
    await space.proxies.create("socks5://denied.example:80", group="denied", kind="mobile", country="DE")
    heavy = await space.proxies.create(
        "socks5://heavy.example:80", group="preferred", kind="mobile", country="DE", max_identities=2
    )
    light = await space.proxies.create(
        "socks5://light.example:80", group="preferred", kind="mobile", country="DE", max_identities=1
    )
    fallback = await space.proxies.create(
        "socks5://later.example:80", group="later", kind="mobile", country="DE"
    )
    for name, scheme, kind, country in (
        ("kind", "socks5", "residential", "DE"),
        ("country", "socks5", "mobile", "PL"),
        ("scheme", "http", "mobile", "DE"),
    ):
        await space.proxies.create(
            f"{scheme}://{name}.example:80", group="preferred", kind=kind, country=country
        )
    resting = await space.proxies.create(
        "socks5://resting.example:80", group="preferred", kind="mobile", country="DE"
    )
    async with space._tx() as tx:
        await tx.update_proxy(resting.id, {"resting_until": await tx.now() + timedelta(hours=1)})
    await space.proxies.rebind(await _account(space, "existing"), heavy.id, reason="нагрузка", actor="test")
    await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(
            groups=("denied", "preferred", "later"),
            filters=ProxyFilters(kinds=("mobile",), countries=("DE",), schemes=("socks5",)),
        ),
        revision=0,
        actor="test",
    )
    pool = space.pools.define("pool", service="fake_tg")
    for ref, selected in (("light", light), ("heavy", heavy), ("fallback", fallback)):
        identity = await _account(space, ref)
        async with pool.lease(among=[identity], idempotency_key=ref) as lease:
            assert lease.proxy_id == selected.id
            replay = await pool.acquire(among=[identity], idempotency_key=ref)
            assert replay.lease_id == lease.lease_id
        if selected == heavy:
            async with space._tx() as tx:
                await tx.update_proxy(heavy.id, {"resting_until": await tx.now() + timedelta(hours=1)})
            async with pool.lease(among=[identity]) as lease:
                assert lease.proxy_id == heavy.id


@pytest.mark.parametrize("managed", [False, True])
async def test_service_and_proxy_limits_are_independent(space: SpaceHandle, managed: bool) -> None:
    proxy = await space.proxies.create("http://shared.example:80", group="shared", max_identities=1)
    if managed:
        await space.proxies.configure_group(
            "shared", capacity_accounting="allocations", actor="test", reason="ledger"
        )
    rules = ProxyRules(groups=("shared",), assignment=ProxyAssignmentRule(mode="one_to_one"))
    for service in ("fake_tg", "fake_exchange"):
        await space.proxies.save_rules(service, rules, revision=0, actor="test")
    first = await _account(space, "first")
    second = await _account(space, "second")
    exchange = await _account(space, "other", "fake_exchange")
    tg_pool = space.pools.define("telegram", service="fake_tg")
    exchange_pool = space.pools.define("exchange", service="fake_exchange")

    async with tg_pool.lease(among=[first]) as lease:
        assert lease.proxy_id == proxy.id
    with pytest.raises(LeaseUnavailable):
        await exchange_pool.acquire(among=[exchange])
    await space.proxies.update(proxy.id, max_identities=None, actor="test")
    async with exchange_pool.lease(among=[exchange]) as lease:
        assert lease.proxy_id == proxy.id
    with pytest.raises(LeaseUnavailable):
        await tg_pool.acquire(among=[second])
    assert (await space.proxies.list(group="shared")).items[0].bound_count == 2


async def test_unbind_on_ban_keeps_the_other_account_on_shared_proxy(space: SpaceHandle) -> None:
    await space.proxies.create_group("g", title="Общий прокси")
    proxy = await space.proxies.create("http://shared.example:80", group="g", max_identities=None)
    accounts = [await _account(space, ref) for ref in ("banned", "working", "next")]
    pool = space.pools.define(
        "pool",
        service="fake_tg",
        proxy_policy=ProxyPolicy(
            group="g",
            rules=ProxyRules(assignment=ProxyAssignmentRule(mode="many_to_one", accounts_per_proxy=2)),
            binding=ProxyBindingPolicy(mode="immediate", unbind_when=RegionIn("standing", states={"banned"})),
        ),
    )
    for identity in accounts[:2]:
        async with pool.lease(among=[identity]) as lease:
            assert lease.proxy_id == proxy.id
    with pytest.raises(LeaseUnavailable):
        await pool.acquire(among=[accounts[2]])
    await space.identities.observe(
        accounts[0], Observation("standing", None, "banned"), actor="checker", source=ChangeSource.PROBE
    )
    for identity in accounts[1:]:
        async with pool.lease(among=[identity]) as lease:
            assert lease.proxy_id == proxy.id
    async with space._tx() as tx:
        assert {row.identity_id for row in await tx.proxy_bindings(proxy_id=proxy.id)} == set(accounts[1:])


async def test_deferred_binding_uses_allocations_group_in_mixed_list(space: SpaceHandle) -> None:
    await space.proxies.create("http://legacy.example:80", group="legacy")
    await space.proxies.create_group("strict", title="Строгая группа")
    proxy = await space.proxies.create("http://strict.example:80", group="strict")
    identity = await _account(space, "a")
    policy = ProxyPolicy(rules=ProxyRules(groups=("legacy", "strict")), binding=ProxyBindingPolicy())
    pool = space.pools.define("pool", service="fake_tg", proxy_policy=policy)
    async with pool.lease(among=[identity], idempotency_key="job") as lease:
        assert (lease.proxy_id, lease.proxy_assignment_state) == (proxy.id, "reserved")
        await lease.confirm_proxy(reason="проверка")
    result = await space.proxies.reconcile_bindings(
        [identity], service="fake_tg", proxy_policy=policy, actor="test", reason="согласование"
    )
    assert result.applied == [identity]
