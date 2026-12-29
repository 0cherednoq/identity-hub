"""Early expiry must leave delivery, retry and ownership intact on both backends."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from tests.conformance.test_proxy_allocation_events import _events
from tests.conformance.test_proxy_allocation_recovery import _setup

from identity_hub import AuthState, Retention
from identity_hub.clock import FakeClock
from identity_hub.domain.retention import completed_before
from identity_hub.events import EventDraft
from identity_hub.read.events import EventFilters

pytestmark = pytest.mark.conformance

DAY = timedelta(days=1)
CYCLES = frozenset({"events", "lease_history", "proxy_allocations"})
TERMS = {"lease_history": 90 * DAY, "events": 180 * DAY, "operation_keys": 7 * DAY, "completed_work": DAY}


def test_completed_window_is_optional_and_utc_aligned():
    assert Retention().completed_work is None
    for value in (timedelta(0), -DAY):
        with pytest.raises(ValueError, match="completed_work"):
            Retention(completed_work=value)
    assert completed_before(datetime(2026, 3, 1, 12, 58, tzinfo=UTC), DAY) == datetime(
        2026, 2, 28, 12, tzinfo=UTC
    )


def _advance(hub, monkeypatch):
    if isinstance(hub.clock, FakeClock):
        hub.clock.advance(2 * DAY)
    else:

        async def future():
            return datetime.now(UTC) + 2 * DAY

        monkeypatch.setattr(hub._store, "current_time", future)


async def test_closed_work_keeps_cursor_anchor_until_advanced(space, hub_under_test, monkeypatch):
    _, _, (lease,) = await _setup(space)
    await space.proxies.unbind(lease.identity_id, actor="test", reason="cancel")
    await lease.release()
    assert len(await _events(space)) == 4
    store = hub_under_test._store

    async def accept(events):
        return len(events)

    await store.process_events("pin", accept, limit=100)
    _advance(hub_under_test, monkeypatch)
    counts = await store.cleanup_maintenance(TERMS, CYCLES, batch_size=1)
    assert counts["events"] == 3
    assert counts["lease_history"] == counts["proxy_allocations"] == 0
    assert len(await _events(space)) == 1

    async with space._tx(own=True) as tx:
        await space._emit(tx, EventDraft("identity.updated", actor="test"))
    await store.process_events("pin", accept, limit=100)
    counts = await store.cleanup_maintenance(TERMS, CYCLES, batch_size=1)
    assert counts["events"] == counts["lease_history"] == 1
    assert counts["proxy_allocations"] == 0  # longer key horizon
    assert not await _events(space)
    assert not any((await store.cleanup_maintenance(TERMS, CYCLES, batch_size=1)).values())
    if isinstance(hub_under_test.clock, FakeClock):
        assert lease.lease_id not in store._state.history_tokens


async def test_early_expiry_preserves_open_cycles(space, hub_under_test, monkeypatch):
    _, _, (lease,) = await _setup(space)
    _advance(hub_under_test, monkeypatch)
    counts = await hub_under_test._store.cleanup_maintenance(TERMS, CYCLES, batch_size=1)
    assert not any(counts.values())
    assert len(await _events(space)) == 1
    async with space._tx(own=True) as tx:
        assert await tx.proxy_allocation(lease.proxy_allocation_id) is not None


async def test_provider_request_survives_early_expiry(space, hub_under_test, monkeypatch):
    _, _, (lease,) = await _setup(space)
    identity = lease.identity_id
    async with space._tx(own=True) as tx:
        for key in (None, "keep"):
            op = await tx.enqueue_provider_operation(identity, "login", request_key=key)
            (claim,) = await tx.claim_provider_operations(
                "test", limit=1, claim_for=DAY, operation_ids=[op.id]
            )
            assert await tx.apply_provider_operation(claim, "succeeded", result={"attempt": 3})
        pending = await tx.enqueue_provider_operation(identity, "probe:auth")

    _advance(hub_under_test, monkeypatch)
    terms = {**TERMS, "provider_operations": 30 * DAY}
    store = hub_under_test._store
    counts = await store.cleanup_maintenance(terms, frozenset({"provider_operations"}), batch_size=1)
    assert counts["provider_operations"] == 1
    async with space._tx(own=True) as tx:
        saved = await tx.get_request_operation(identity, "login", "keep")
        assert saved is not None and saved.result == {"attempt": 3}
        rows = await tx.list_provider_operations(identity_id=identity)
        assert {row.id for row in rows} == {pending.id, saved.id}


async def _emit_after_close(space, lease, name):
    async with space._tx(own=True) as tx:
        await space._emit(
            tx, EventDraft(name, actor="test", identity_id=lease.identity_id, lease_id=lease.lease_id)
        )


async def test_login_failure_does_not_pin_history(space, hub_under_test, monkeypatch):
    _, _, (lease,) = await _setup(space)
    assert lease.proxy_id is not None
    await space._restore_auth(lease, AuthState.AUTHENTICATED, None, "CancelledError")
    await space.proxies.unbind(lease.identity_id, actor="test", reason="cancel")
    await lease.release()
    await _emit_after_close(space, lease, "identity.login.failed")
    store = hub_under_test._store

    async def accept(events):
        return len(events)

    await store.process_events("checker", accept, limit=100)
    _advance(hub_under_test, monkeypatch)
    # A short window is opt-in and requires the joint events/history sweep.
    ordinary = {k: v for k, v in TERMS.items() if k != "completed_work"}
    assert not any((await store.cleanup_maintenance(ordinary, CYCLES)).values())
    assert not any((await store.cleanup_maintenance(TERMS, frozenset({"events"}))).values())
    counts = await store.cleanup_maintenance(TERMS, CYCLES, batch_size=1)
    assert counts["events"] == 4
    assert counts["lease_history"] == 1
    # Both the real interrupted login and a failure with no proxy context
    # survive delivery independently of the lease and the current binding.
    page = await space.admin.event_page(filters=EventFilters(type="identity.login.failed"))
    assert len(page.items) == 2
    assert {item.proxy_id for item in page.items} == {None, lease.proxy_id}
    assert not any((await store.cleanup_maintenance(TERMS, CYCLES, batch_size=1)).values())


async def test_pending_proxy_webhook_keeps_event_and_history(space, hub_under_test, monkeypatch):
    endpoint = await space.webhooks.create(
        url="https://hooks.example.test/early",
        secret=SecretStr("s"),
        event_types=["proxy.reservation.created"],
    )
    _, _, (lease,) = await _setup(space)
    await space.proxies.unbind(lease.identity_id, actor="test", reason="cancel")
    await lease.release()
    await _emit_after_close(space, lease, "identity.updated")
    store = hub_under_test._store
    await store.process_events("webhooks", hub_under_test._webhook_dispatcher.handle_events, limit=100)
    assert len(await space.webhooks.deliveries(endpoint.id)) == 1
    _advance(hub_under_test, monkeypatch)
    counts = await store.cleanup_maintenance(TERMS, CYCLES, batch_size=1)
    assert counts["events"] == 3
    assert counts["lease_history"] == 0
    assert [e.type for e in await _events(space)] == ["proxy.reservation.created"]
