"""Short, infrastructure-free checks for the storage and analytics boundary."""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.sql import select

from identity_hub import IdentityHub
from identity_hub.analytics.daily import day_bounds
from identity_hub.analytics.model import HOUR, SERIES, Scope, first_full_hour, intervals, report
from identity_hub.events.catalog import CATALOG, EVENT_CODES
from identity_hub.postgres.models import EventTypeCode, IdentityHubBase
from identity_hub.postgres.read_schema import ReadSchema
from identity_hub.testing import MemoryStore

NOW = datetime(2026, 12, 29, 0, 23, tzinfo=UTC)


def test_every_event_round_trips_and_filters_use_smallint() -> None:
    codec = EventTypeCode()
    pg = dialect()
    assert set(CATALOG) <= EVENT_CODES.keys()
    assert len(EVENT_CODES) == len(set(EVENT_CODES.values()))
    for name, code in EVENT_CODES.items():
        assert codec.process_bind_param(name, pg) == code
        assert codec.process_result_value(code, pg) == name
    events = ReadSchema("test").events
    stmt = select(events.c.type).where(events.c.type.in_(["identity.updated"]))
    assert "IN (3)" in str(stmt.compile(dialect=pg, compile_kwargs={"literal_binds": True}))


def test_auth_day_uses_local_midnights_including_dst() -> None:
    zone = ZoneInfo("Europe/Berlin")
    for day, length in ((date(2025, 3, 30), 23), (date(2025, 10, 26), 25)):
        start, end = day_bounds(day, zone)
        assert (end - start) == timedelta(hours=length)
        assert start.astimezone(zone).hour == end.astimezone(zone).hour == 0
        assert end == day_bounds(day + timedelta(days=1), zone)[0]


def test_hours_and_coverage() -> None:
    start = first_full_hour(NOW)
    assert first_full_hour(start) == start
    assert start == NOW.replace(minute=0) + HOUR
    assert len(intervals(NOW, "7d")) == 168
    assert len(SERIES) <= 128
    assert not {"event.lease.acquired", "event.lease.released"}.intersection(SERIES.values())
    previous = start - 2 * HOUR
    rows = [(previous, NOW, 1001, 5), (previous, NOW, 1002, 3)]
    data = report("24h", NOW, rows)
    assert len(data.points) == 24
    assert data.points[0].start == previous - timedelta(hours=23)
    assert data.points[-2].coverage == "missing" and data.points[-2].counts is None
    assert data.points[-1].coverage == "partial"
    assert data.points[-1].counts == {"leases.acquired": 5, "leases.released": 3}
    assert report("24h", NOW, rows + rows) == data
    assert report("24h", NOW, [(previous, NOW, None, None)]).points[-1].counts == {}
    with pytest.raises(ValueError):
        Scope(uuid4(), "")


async def test_core_has_no_analytics_lifecycle() -> None:
    forbidden = ("ih_stats_", "ih_state_snapshot", "ih_field_hour", "ih_field_sample")
    assert not any(name.startswith(forbidden) for name in IdentityHubBase.metadata.tables)
    async with IdentityHub(store=MemoryStore()) as hub:
        await hub.spaces.ensure("test")
        await hub.dispatcher.run_once(limit=1)
        await hub.maintenance.run_all()
        assert not hasattr(hub, "flush_metrics")
        assert not hasattr(hub._store, "replace_rollups")
        assert not hasattr(hub.space("test"), "analytics")


def test_persisted_audit_names_remain_distinct_and_readable() -> None:
    from identity_hub.read.events import EventFilters, _allowed_types

    for code, name in ((69, "identity.secret.revealed"), (70, "proxy.secret.revealed")):
        assert name not in CATALOG
        assert EventTypeCode().process_result_value(code, dialect()) == name
        assert _allowed_types(EventFilters(type=name, group="secrets")) == {name}
