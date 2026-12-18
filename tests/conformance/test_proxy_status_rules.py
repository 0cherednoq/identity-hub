"""Действия по статусу аккаунта и блок «После отвязки»."""

from uuid import UUID

import pytest
from tests.fixtures.api import register

from identity_hub import (
    ChangeSource,
    LeaseUnavailable,
    Observation,
    ProxyAccountStatusRules,
    ProxyAfterUnbindRule,
    ProxyAssignmentRule,
    ProxyBindingPolicy,
    ProxyPolicy,
    ProxyRules,
    RegionIn,
    SpaceHandle,
    ValidationFailed,
)

pytestmark = pytest.mark.conformance


async def _account(space: SpaceHandle, name: str) -> UUID:
    result = await register(
        space, service="fake_tg", external_ref=name, lifecycle="ready", session={"auth_key": "k"}
    )
    return result.identity_id


async def _ban(space: SpaceHandle, identity_id: UUID) -> None:
    await space.identities.observe(
        identity_id, Observation("standing", None, "banned"), actor="checker", source=ChangeSource.PROBE
    )


async def _holders(space: SpaceHandle, proxy_id: UUID) -> set[UUID]:
    async with space._tx() as tx:
        return {row.identity_id for row in await tx.proxy_bindings(proxy_id=proxy_id)}


def _rules(after: ProxyAfterUnbindRule | None = None) -> ProxyRules:
    return ProxyRules(
        groups=("g",),
        assignment=ProxyAssignmentRule(mode="many_to_one", accounts_per_proxy=3),
        account_status=ProxyAccountStatusRules(banned="unbind"),
        after_unbind=after,
    )


@pytest.mark.parametrize("saved_before_pairs", [True, False])
async def test_saved_unbind_on_ban_returns_proxy_to_group(
    space: SpaceHandle, saved_before_pairs: bool
) -> None:
    await space.proxies.create_group("g", title="Группа")
    proxy = await space.proxies.create("http://shared.example:80", group="g", max_identities=None)
    banned, working = [await _account(space, ref) for ref in ("banned", "working")]
    if saved_before_pairs:
        await space.proxies.save_rules("fake_tg", _rules(), revision=0, actor="admin")
    else:
        await space.proxies.save_rules("fake_tg", ProxyRules(groups=("g",)), revision=0, actor="admin")
    pool = space.pools.define("pool", service="fake_tg")
    for identity in (banned, working):
        async with pool.lease(among=[identity]) as lease:
            assert lease.proxy_id == proxy.id
    if not saved_before_pairs:
        await space.proxies.save_rules("fake_tg", _rules(), revision=1, actor="admin")

    await _ban(space, banned)
    assert await _holders(space, proxy.id) == {working}
    current = await space.proxies.get(proxy.id)
    assert current.enabled and current.resting_until is None
    newcomer = await _account(space, "newcomer")
    async with pool.lease(among=[newcomer]) as lease:
        assert lease.proxy_id == proxy.id


async def test_rest_after_unbind_keeps_other_accounts_on_proxy(space: SpaceHandle) -> None:
    await space.proxies.create_group("g", title="Группа")
    proxy = await space.proxies.create("http://shared.example:80", group="g", max_identities=None)
    await space.proxies.save_rules(
        "fake_tg", _rules(ProxyAfterUnbindRule(action="rest", rest_hours=2)), revision=0, actor="admin"
    )
    banned, working = [await _account(space, ref) for ref in ("banned", "working")]
    pool = space.pools.define("pool", service="fake_tg")
    for identity in (banned, working):
        async with pool.lease(among=[identity]) as lease:
            assert lease.proxy_id == proxy.id

    await _ban(space, banned)
    rested = await space.proxies.get(proxy.id)
    assert rested.enabled and rested.resting_until is not None
    # Бан одного при N к 1 не отнимает прокси у остальных: отдых закрывает только новые пары.
    async with pool.lease(among=[working]) as lease:
        assert lease.proxy_id == proxy.id
    assert await _holders(space, proxy.id) == {working}
    with pytest.raises(LeaseUnavailable):
        await pool.acquire(among=[await _account(space, "newcomer")])


async def test_disable_after_unbind(space: SpaceHandle) -> None:
    await space.proxies.create_group("g", title="Группа")
    proxy = await space.proxies.create("http://single.example:80", group="g", max_identities=None)
    await space.proxies.save_rules(
        "fake_tg", _rules(ProxyAfterUnbindRule(action="disable")), revision=0, actor="admin"
    )
    banned = await _account(space, "banned")
    pool = space.pools.define("pool", service="fake_tg")
    async with pool.lease(among=[banned]) as lease:
        assert lease.proxy_id == proxy.id
    await _ban(space, banned)
    disabled = await space.proxies.get(proxy.id)
    assert not disabled.enabled and disabled.disabled_reason is not None
    assert await _holders(space, proxy.id) == set()


async def test_code_binding_works_together_with_status_actions(space: SpaceHandle) -> None:
    await space.proxies.create_group("g", title="Группа")
    proxy = await space.proxies.create("http://shared.example:80", group="g", max_identities=None)
    accounts = [await _account(space, ref) for ref in ("banned", "retired", "working")]
    policy = ProxyPolicy(
        group="g",
        rules=ProxyRules(account_status=ProxyAccountStatusRules(retired="unbind")),
        binding=ProxyBindingPolicy(mode="immediate", unbind_when=RegionIn("standing", states={"banned"})),
    )
    pool = space.pools.define("pool", service="fake_tg", proxy_policy=policy)
    for identity in accounts:
        async with pool.lease(among=[identity]) as lease:
            assert lease.proxy_id == proxy.id
    await _ban(space, accounts[0])
    await space.identities.retire(accounts[1], actor="admin", reason="вывод")
    assert await _holders(space, proxy.id) == {accounts[2]}


async def test_status_actions_on_legacy_group_explain_the_step(space: SpaceHandle) -> None:
    await space.proxies.create("http://legacy.example:80", group="legacy")
    with pytest.raises(ValidationFailed, match=r"configure_group\('legacy'"):
        await space.proxies.save_rules(
            "fake_tg",
            ProxyRules(groups=("legacy",), account_status=ProxyAccountStatusRules(banned="unbind")),
            revision=0,
            actor="admin",
        )
    snapshot = await space.proxies.get_rules("fake_tg")
    assert snapshot.revision == 0
    await space.proxies.configure_group(
        "legacy", capacity_accounting="allocations", actor="admin", reason="строгий учёт"
    )
    saved = await space.proxies.save_rules(
        "fake_tg",
        ProxyRules(groups=("legacy",), account_status=ProxyAccountStatusRules(banned="unbind")),
        revision=0,
        actor="admin",
    )
    assert saved.binding is not None and saved.binding.mode == "immediate"


async def test_rules_impact_counts_status_actions(space: SpaceHandle) -> None:
    await space.proxies.create_group("g", title="Группа")
    proxy = await space.proxies.create("http://shared.example:80", group="g", max_identities=None)
    paired = [await _account(space, ref) for ref in ("banned", "working")]
    for identity in paired:
        await space.proxies.rebind(identity, proxy.id, reason="начало", actor="test")
    await _ban(space, paired[0])
    await _account(space, "free")
    planned = await space.proxies.save_rules("fake_tg", _rules(), revision=0, actor="admin", dry_run=True)
    assert planned.impact is not None
    assert (planned.impact.lose, planned.impact.gain, planned.impact.waiting) == (1, 1, 0)
