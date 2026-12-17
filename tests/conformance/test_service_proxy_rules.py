"""Приоритет блоков, сохранение правил и обновление снимка воркера."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from tests.fixtures.api import register
from tests.fixtures.services import FAKE_TG

from identity_hub import (
    ConcurrentModification,
    IdentityHub,
    ProxyAccountStatusRules,
    ProxyAfterUnbindRule,
    ProxyAssignmentRule,
    ProxyDownPolicy,
    ProxyFilters,
    ProxyPolicy,
    ProxyReplacementRule,
    ProxyRules,
    SpaceHandle,
    ValidationFailed,
)
from identity_hub.clock import FakeClock

pytestmark = pytest.mark.conformance


async def test_blocks_resolve_independently_and_closed_values_survive_code_changes(
    space: SpaceHandle,
) -> None:
    service = "fake_tg"
    before = await space.proxies.get_rules(service)
    assert before.revision == 0 and set(before.sources.values()) == {"default"}
    initial = await space.proxies.save_rules(
        service,
        ProxyRules(
            groups=("saved",),
            assignment=ProxyAssignmentRule(mode="one_to_one"),
            filters=ProxyFilters(countries=("de",)),
            account_status=ProxyAccountStatusRules(banned="unbind"),
            replacement=ProxyReplacementRule(after_hours=4),
            after_unbind=ProxyAfterUnbindRule(action="rest", rest_hours=2),
        ),
        revision=0,
        actor="operator",
    )
    assert initial.revision == 1 and set(initial.sources.values()) == {"saved"}
    assert initial.rules.filters == ProxyFilters(countries=("DE",))
    assert initial.updated_by == "operator" and initial.updated_at is not None

    locked = replace(
        FAKE_TG,
        proxy_policy=ProxyPolicy(
            group="service",
            sticky=True,
            rules=ProxyRules(filters=ProxyFilters(kinds=("mobile",))),
            initial=frozenset({"filters"}),
        ),
    )
    hub = IdentityHub(store=space.hub._store, services=[locked])
    await hub.start()
    other = hub.space(f"{space.slug}-other", create=True)
    pool = other.pools.define(
        "pool", service=service, proxy_policy=ProxyPolicy(group="pool", on_proxy_down=ProxyDownPolicy.WAIT)
    )
    effective = await other.proxies.get_rules(service, pool=pool)
    assert effective.sources == {
        "assignment": "service",
        "groups": "pool",
        "filters": "saved",
        "account_status": "saved",
        "replacement": "pool",
        "after_unbind": "saved",
    }
    assert effective.rules.groups == ("pool",)
    assert effective.rules.assignment == ProxyAssignmentRule()
    assert effective.on_proxy_down is ProxyDownPolicy.WAIT

    with pytest.raises(ValidationFailed, match=r"assignment.*service"):
        await other.proxies.save_rules(
            service, ProxyRules(assignment=ProxyAssignmentRule()), revision=1, actor="op"
        )
    with pytest.raises(ValidationFailed, match=r"groups.*pool"):
        await other.proxies.save_rules(
            service, ProxyRules(groups=("other",)), revision=1, actor="op", pool=pool
        )
    changed = await other.proxies.save_rules(
        service, ProxyRules(filters=ProxyFilters(schemes=("https",))), revision=1, actor="op", pool=pool
    )
    assert changed.rules.filters == ProxyFilters(schemes=("https",))
    with pytest.raises(ConcurrentModification):
        await space.proxies.save_rules(service, ProxyRules(groups=("stale",)), revision=1, actor="op")

    restored = await space.proxies.get_rules(service)
    assert restored.revision == 2
    assert restored.rules.groups == initial.rules.groups
    assert restored.rules.assignment == initial.rules.assignment
    assert restored.rules.account_status == initial.rules.account_status
    assert restored.rules.replacement == initial.rules.replacement
    assert restored.rules.after_unbind == initial.rules.after_unbind


async def test_worker_refreshes_saved_rules_without_reading_them_each_lease(space: SpaceHandle) -> None:
    service = "fake_tg"
    clock = space.hub.clock
    if not isinstance(clock, FakeClock):
        clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    declared = replace(FAKE_TG, proxy_policy=ProxyPolicy(group="initial", initial=frozenset({"groups"})))
    worker = IdentityHub(store=space.hub._store, services=[declared], clock=clock)
    await worker.start()
    worker_space = worker.space(space.slug)
    fallback = await space.proxies.create("http://initial.example:80", group="initial")
    saved = await space.proxies.create("http://saved.example:80", group="saved")
    identity = await register(
        space, service=service, external_ref="a", lifecycle="ready", session={"auth_key": "k"}
    )
    pool = worker_space.pools.define(
        "pool",
        service=service,
        proxy_policy=ProxyPolicy(group="initial", sticky=False, initial=frozenset({"groups"})),
    )

    assert (await worker_space.proxies.get_rules(service, pool=pool)).sources["groups"] == "pool_initial"
    async with pool.lease(among=[identity.identity_id]) as lease:
        assert lease.proxy_id == fallback.id
    await space.proxies.save_rules(service, ProxyRules(groups=("saved",)), revision=0, actor="op")
    async with pool.lease(among=[identity.identity_id]) as lease:
        assert lease.proxy_id == fallback.id
    clock.advance(6)
    async with pool.lease(among=[identity.identity_id]) as lease:
        assert lease.proxy_id == saved.id
