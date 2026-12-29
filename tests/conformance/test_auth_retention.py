"""Shorter login windows do not require changes to delivery or to application state."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from tests.conformance.test_completed_work import DAY, _advance

from identity_hub import Retention
from identity_hub.domain.retention import event_cutoffs
from identity_hub.events import EventDraft

pytestmark = pytest.mark.conformance

EVENTS = frozenset({"events"})
DEFAULT = {"events": 180 * DAY}
SHORT = {**DEFAULT, "login_failures": DAY, "auth_changes": DAY}
AUTH = "identity.auth.changed"
FAIL = "identity.login.failed"


def test_short_windows_are_independent_and_optional():
    for name in ("login_failures", "auth_changes"):
        assert getattr(Retention(), name) is None
        for invalid in (timedelta(), -DAY):
            with pytest.raises(ValueError, match=name):
                Retention(**{name: invalid})
    now = datetime(2026, 12, 28, 23, 8, tzinfo=UTC)
    assert event_cutoffs(now, DEFAULT) == {}
    assert event_cutoffs(now, {**SHORT, "events": DAY}) == {}
    assert event_cutoffs(now, {**SHORT, "auth_changes": 7 * DAY}) == {
        AUTH: datetime(2026, 12, 21, 23, tzinfo=UTC),
        FAIL: datetime(2026, 12, 27, 23, tzinfo=UTC),
    }


async def _write(space, *types):
    async with space._tx(own=True) as tx:
        for kind in types:
            await space._emit(tx, EventDraft(kind, actor="test"))


async def _ack(events):
    return len(events)


async def test_login_windows_do_not_shorten_other_events(space, hub_under_test, monkeypatch):
    store = hub_under_test._store
    keep = ["identity.login.succeeded", "identity.updated", "identity.session.updated"]
    await _write(space, AUTH, FAIL, *keep, FAIL, AUTH, FAIL)
    _advance(hub_under_test, monkeypatch)

    async def sweep(**terms):
        result = await store.cleanup_maintenance({**DEFAULT, **terms}, EVENTS, batch_size=1)
        return result["events"]

    assert await sweep(completed_work=DAY) == 0
    assert await sweep(login_failures=DAY, auth_changes=7 * DAY) == 3
    assert await sweep(login_failures=DAY) == 0
    assert await sweep(auth_changes=DAY) == 2
    assert await sweep(**SHORT) == 0
    seen = []

    async def collect(events):
        seen.extend(event.type for event in events)
        return len(events)

    await store.process_events("reader", collect, limit=100)
    assert seen == keep


async def test_auth_windows_keep_cursor_anchor_and_unread_tail(space, hub_under_test, monkeypatch):
    store = hub_under_test._store
    await _write(space, AUTH, FAIL, AUTH, FAIL)

    async def first_two(events):
        assert [e.type for e in events] == [AUTH, FAIL, AUTH, FAIL]
        return 2

    await store.process_events("held", first_two, limit=100)
    _advance(hub_under_test, monkeypatch)
    counts = await store.cleanup_maintenance(SHORT, EVENTS, batch_size=1)
    assert counts == {"events": 1, "events_retained": 3, "events_held_by:held": 3}
    # Overlapping ordinary and short windows must not count a held row twice.
    counts = await store.cleanup_maintenance({**SHORT, "events": DAY}, EVENTS, batch_size=1)
    assert counts == {"events": 0, "events_retained": 3, "events_held_by:held": 3}
    await _write(space, "identity.updated")
    assert await store.process_events("held", _ack, limit=100) == 3
    assert await store.cleanup_maintenance(SHORT, EVENTS, batch_size=1) == {"events": 3}


async def test_auth_windows_keep_pending_webhook_and_clean_past_it(space, hub_under_test, monkeypatch):
    endpoint = await space.webhooks.create(
        url="https://hooks.example.test/failed", secret=SecretStr("s"), event_types=[FAIL]
    )
    await _write(space, FAIL, AUTH, "identity.updated")
    store = hub_under_test._store
    await store.process_events("webhooks", hub_under_test._webhook_dispatcher.handle_events, limit=100)
    _advance(hub_under_test, monkeypatch)
    assert (await store.cleanup_maintenance(SHORT, EVENTS, batch_size=1))["events"] == 1
    (delivery,) = await space.webhooks.deliveries(endpoint.id)
    seen = []

    async def collect(events):
        seen.extend(e.event_id for e in events if e.type == FAIL)
        return len(events)

    await store.process_events("reader", collect, limit=100)
    assert seen == [delivery.event_id]
