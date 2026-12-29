"""Short retention is explicit. Writes and subscription payloads stay intact."""

from dataclasses import replace
from datetime import timedelta

import pytest
from pydantic import SecretStr
from tests.conformance.test_completed_work import CYCLES, DAY, _advance
from tests.conformance.test_proxy_allocation_recovery import _setup

from identity_hub import IdentityHub, MaintenanceSchedule, Retention
from identity_hub.domain.idempotency import LEASE_FAMILY, namespace
from identity_hub.domain.retention import SHORT_WINDOWS
from identity_hub.events import EventDraft
from identity_hub.store.base import IdempotencyRequest
from identity_hub.testing import MemoryStore

pytestmark = pytest.mark.conformance

UPDATED = "identity.updated"
SESSION = "identity.session.updated"
EVENTS = frozenset({"events"})


def test_cleanup_pause_can_be_disabled():
    assert MaintenanceSchedule().cleanup_pause_seconds == 0.01
    assert MaintenanceSchedule(cleanup_pause_seconds=0).cleanup_pause_seconds == 0
    with pytest.raises(ValueError, match="cleanup_batch_size"):
        MaintenanceSchedule(cleanup_batch_size=0)
    for invalid in (-1, float("inf"), float("nan")):
        with pytest.raises(ValueError, match="cleanup_pause_seconds"):
            MaintenanceSchedule(cleanup_pause_seconds=invalid)


def test_profile_only_changes_short_windows():
    ordinary = Retention()
    compact = Retention.compact()
    assert replace(compact, **dict.fromkeys(SHORT_WINDOWS)) == ordinary
    for name in SHORT_WINDOWS:
        assert getattr(ordinary, name) is None
        assert getattr(compact, name) == 2 * DAY
        for window in (timedelta(), -DAY):
            with pytest.raises(ValueError, match=name):
                replace(compact, **{name: window})


async def test_profile_reaches_maintenance():
    options = replace(Retention.compact(DAY), session_updates=None, identity_updates=3 * DAY)
    async with IdentityHub(store=MemoryStore(), retention=options) as hub:
        settings = hub.maintenance._retention()
        assert "session_updates" not in settings
        assert settings["identity_updates"] == 3 * DAY
        assert settings["released_allocations"] == settings["completed_work"] == DAY
        assert settings["operation_keys"] == 7 * DAY
        assert settings["events"] == 180 * DAY


async def _emit(space, *kinds):
    async with space._tx(own=True) as tx:
        for kind in kinds:
            await space._emit(tx, EventDraft(kind, actor="test", data={"fields": ["labels"]}))


async def test_separate_update_windows_preserve_other_audit(space, hub_under_test, monkeypatch):
    await _emit(space, UPDATED, SESSION, "identity.credentials.updated", UPDATED, SESSION)
    _advance(hub_under_test, monkeypatch)
    store = hub_under_test._store
    terms = {"events": 180 * DAY, "identity_updates": DAY, "session_updates": 7 * DAY}
    assert await store.cleanup_maintenance(terms, EVENTS, batch_size=1) == {"events": 2}
    assert await store.cleanup_maintenance(terms, EVENTS, batch_size=1) == {"events": 0}
    terms["session_updates"] = DAY
    assert await store.cleanup_maintenance(terms, EVENTS, batch_size=1) == {"events": 2}
    seen = []

    async def collect(events):
        seen.extend(event.type for event in events)
        return len(events)

    await store.process_events("audit", collect, limit=100)
    assert seen == ["identity.credentials.updated"]


async def test_update_webhook_and_cursor_protect_original_payload(space, hub_under_test, monkeypatch):
    endpoint = await space.webhooks.create(
        url="https://hooks.example.test/profile", secret=SecretStr("s"), event_types=[UPDATED]
    )
    await _emit(space, UPDATED, SESSION, SESSION)
    store = hub_under_test._store
    await store.process_events("webhooks", hub_under_test._webhook_dispatcher.handle_events, limit=100)
    (delivery,) = await space.webhooks.deliveries(endpoint.id)
    _advance(hub_under_test, monkeypatch)
    terms = {"events": 180 * DAY, "identity_updates": DAY, "session_updates": DAY}
    counts = await store.cleanup_maintenance(terms, EVENTS, batch_size=1)
    assert counts == {"events": 1, "events_retained": 1, "events_held_by:webhooks": 1}
    seen = []

    async def collect(events):
        seen.extend(e for e in events if e.type in (SESSION, UPDATED))
        return len(events)

    await store.process_events("audit", collect, limit=100)
    assert [e.type for e in seen] == [UPDATED, SESSION]
    assert seen[0].event_id == delivery.event_id
    assert seen[0].data == {"fields": ["labels"]}


async def test_unkeyed_release_window_and_issuance_guard(space, hub_under_test, monkeypatch):
    other = hub_under_test.space("other-space", create=True)
    for handle in (space, other):
        _, _, leases = await _setup(
            handle,
            count=2,
            group="first" if handle is space else "second",
            start=9000 if handle is space else 9100,
        )
        for lease in leases:
            await handle.proxies.unbind(lease.identity_id, actor="test", reason="done")
            await lease.release()
    async with space._tx(own=True) as tx:
        request = IdempotencyRequest(
            namespace=namespace(tx.space.id, LEASE_FAMILY),
            key="pin",
            operation=LEASE_FAMILY,
            fingerprint="0" * 64,
            ttl=7 * DAY,
        )
        assert (await tx.claim_idempotency_key(request)).claimed
        await tx.complete_idempotency_key(
            request.namespace,
            request.key,
            "succeeded",
            result_type=LEASE_FAMILY,
            result_version=1,
            result={"answer": 42},
        )
    _advance(hub_under_test, monkeypatch)
    store = hub_under_test._store
    terms = {
        "events": 180 * DAY,
        "lease_history": 90 * DAY,
        "completed_work": DAY,
        "released_allocations": DAY,
        "operation_keys": 7 * DAY,
    }
    # The independent release window cannot discard retained history.
    assert await store.cleanup_maintenance(terms, frozenset({"proxy_allocations"})) == {
        "proxy_allocations": 0
    }
    counts = await store.cleanup_maintenance(terms, CYCLES, batch_size=1)
    assert counts["lease_history"] == 4
    assert counts["proxy_allocations"] == 2
    assert not any((await store.cleanup_maintenance(terms, CYCLES, batch_size=1)).values())
    async with space._tx(own=True) as tx:
        replay = await tx.claim_idempotency_key(request)
        assert not replay.claimed and replay.result == {"answer": 42}
    async with other._tx(own=True) as tx:
        for lease in leases:
            assert await tx.proxy_allocation(lease.proxy_allocation_id) is None
