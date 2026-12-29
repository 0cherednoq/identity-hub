"""Current facts must survive deletion of every closed lease and event."""

from dataclasses import replace
from datetime import timedelta

import pytest
from tests.conformance.test_lease_rotation import _ready
from tests.conformance.test_server_admins_behaviour import FailingAuthenticator
from tests.fixtures.services import FAKE_TG

from identity_hub import IdentityCreate, LoginFailure, LoginOutcome, Override, ProxyPolicy
from identity_hub.clock import FakeClock
from identity_hub.read.events import EventFilters
from identity_hub.read.search import AccountSearchOptions

pytestmark = pytest.mark.conformance


def _tick(hub):
    if isinstance(hub.clock, FakeClock):
        hub.clock.advance(timedelta(minutes=1))


async def _expire(hub, table):
    counts = await hub._store.cleanup_maintenance(
        {table: -timedelta(days=1)}, frozenset({table}), batch_size=2
    )
    return counts[table]


async def test_account_search_uses_last_acquisition_even_after_purge(space, hub_under_test):
    first, second, never = await _ready(space, 3)
    pool = space.pools.define("work", service="fake_tg", holder="w")

    async def acquire(identity_id):
        _tick(hub_under_test)
        lease = await pool.acquire(among=[identity_id])
        await lease.release()
        return (await space.identities.get(identity_id)).last_leased_at

    old = await acquire(first)
    middle = await acquire(second)
    recent = await acquire(first)
    assert old < middle < recent

    async def search(**bounds):
        options = AccountSearchOptions(sort_by="last_leased_at", sort_desc=False, **bounds)
        items = []
        after = None
        for _ in range(4):
            page = await space.admin.identity_page("", options=options, limit=1, after=after)
            items.extend((i.id, i.last_leased_at) for i in page.items)
            after = page.next_cursor
            if after is None:
                return items
        pytest.fail("cursor did not advance")

    for purge in (False, True):
        if purge:
            assert await _expire(hub_under_test, "lease_history") == 3
        assert await search() == [(second, middle), (first, recent), (never, None)]
        assert await search(last_leased_from=old, last_leased_to=recent) == [(second, middle)]
        assert await search(last_leased_from=recent) == [(first, recent)]
        assert (await space.identities.get(first)).last_leased_at == recent


async def test_auth_and_lifecycle_keep_transition_dates_per_slot(space, hub_under_test):
    account = await space.identities.create(
        IdentityCreate(service="fake_tg", external_ref="acct", session={"auth_key": "a"}), actor="test"
    )
    assert account.lifecycle_changed_at == account.created_at

    async def slots():
        card = await space.identities.card(account.id)
        return {r.key: r for r in card.regions if r.region == "auth"}

    async def change(region, key, state):
        _tick(hub_under_test)
        await space.identities.override(account.id, Override(region, key, state, "test", "test"))

    initial = (await slots())["default"]
    assert initial.last_authenticated_at == account.first_authenticated_at
    assert initial.last_session_invalid_at is None
    await change("auth", "backup", "session_invalid")
    backup = (await slots())["backup"]
    assert backup.last_authenticated_at is None
    assert backup.last_session_invalid_at is not None
    await change("auth", "default", "session_invalid")
    invalid = (await slots())["default"]
    assert invalid.last_session_invalid_at > backup.last_session_invalid_at
    assert invalid.last_authenticated_at == initial.last_authenticated_at
    await change("auth", "default", "authenticated")
    renewed = (await slots())["default"]
    assert renewed.last_authenticated_at > invalid.last_session_invalid_at
    assert renewed.last_session_invalid_at == invalid.last_session_invalid_at
    assert (await space.identities.get(account.id)).lifecycle_changed_at == account.created_at
    await change("auth", "default", "authenticated")
    await change("lifecycle", None, "retired")
    current = await space.identities.get(account.id)
    assert current.lifecycle_changed_at > account.created_at
    await change("lifecycle", None, "retired")
    assert await _expire(hub_under_test, "events") > 0
    assert (await space.identities.get(account.id)).lifecycle_changed_at == current.lifecycle_changed_at
    after = await slots()
    assert after["default"].last_authenticated_at == renewed.last_authenticated_at
    assert after["default"].last_session_invalid_at == invalid.last_session_invalid_at
    assert after["backup"].last_session_invalid_at == backup.last_session_invalid_at


async def test_card_does_not_show_last_account_write_as_state_change(space, hub_under_test):
    (account,) = await _ready(space, 1)
    initial = await space.identities.get(account)
    assert initial.lifecycle_changed_at == initial.availability_changed_at == initial.created_at
    _tick(hub_under_test)
    await space.identities.override(account, Override("availability", None, "quarantined", "ops", "test"))
    current = await space.identities.get(account)
    assert current.availability_changed_at > initial.created_at
    _tick(hub_under_test)
    await space.identities.override(account, Override("auth", "default", "session_invalid", "ops", "test"))
    card = await space.identities.card(account)
    dates = {r.region: r.changed_at for r in card.regions}
    assert card.identity.updated_at > current.availability_changed_at
    assert dates["availability"] == current.availability_changed_at
    assert dates["lifecycle"] == initial.created_at
    (item,) = (await space.admin.human_queue(kind="quarantine")).items
    assert item.occurred_at == current.availability_changed_at


async def test_login_failure_identifies_original_proxy_without_lease_lookup(space, hub_under_test):
    service = replace(
        FAKE_TG,
        name="login_proxy",
        authenticator=FailingAuthenticator(LoginFailure("proxy_auth_rejected", retryable=False)),
        proxy_policy=ProxyPolicy(group="login"),
    )
    hub_under_test.register_service(service)
    await hub_under_test.start()
    proxy = await space.proxies.create("http://127.0.0.1:9010", group="login")
    account = await space.identities.create(
        IdentityCreate(service=service.name, external_ref="test", credentials={"phone": "+100"}), actor="test"
    )
    assert await space.auth.login(account.id) is LoginOutcome.FAILED
    assert await _expire(hub_under_test, "lease_history") == 1
    page = await space.admin.event_page(filters=EventFilters(type="identity.login.failed"))
    (failure,) = page.items
    assert failure.proxy_id == proxy.id
    assert failure.identity_id == account.id
    assert failure.data["code"] == "proxy_auth_rejected"


async def test_proxy_checks_have_independent_outcomes(space, hub_under_test):
    proxy = await space.proxies.create("http://127.0.0.1:9000", group="g")

    async def probe(result):
        async def checker(url):
            if result is None:
                raise RuntimeError("checker unavailable")
            return result

        _tick(hub_under_test)
        await space.proxies.recheck_many([proxy.id], checker, actor="test")
        return await space.proxies.get(proxy.id)

    ok = await probe(True)
    assert ok.last_check_success_at == ok.checked_at and ok.checked_at is not None
    assert ok.last_check_failure_at is None
    down = await probe(False)
    assert down.last_check_failure_at == down.checked_at > ok.checked_at
    assert down.last_check_success_at == ok.last_check_success_at
    unknown = await probe(None)
    assert unknown.last_check_failure_at == down.last_check_failure_at
    assert unknown.last_check_success_at == ok.last_check_success_at
    up = await probe(True)
    assert up.last_check_success_at > down.last_check_failure_at
    assert await _expire(hub_under_test, "events") > 0
    saved = await space.proxies.get(proxy.id)
    assert saved.last_check_success_at == up.last_check_success_at
    assert saved.last_check_failure_at == down.last_check_failure_at
