"""Test the migration and daily report on known states (masked dumps lose the JSON)."""

from datetime import timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub.analytics.collector import Collector
from identity_hub.analytics.daily import day_bounds, read_auth_day
from identity_hub.analytics.model import Scope
from identity_hub.analytics.schema import migrate as migrate_reports
from identity_hub.analytics.storage import purge
from identity_hub.postgres.migrate import migrate

pytestmark = pytest.mark.pg


async def test_first_auth_backfill_and_daily_distinct(engine: AsyncEngine) -> None:
    schema = "ih_first_" + uuid4().hex
    scope = Scope(uuid4(), "fake_tg")
    zone = ZoneInfo("Europe/Kyiv")
    a, b, c = uuid4(), uuid4(), uuid4()
    try:
        await migrate(engine, db_schema=schema, revision="0063")
        async with engine.begin() as conn:
            await conn.execute(text(f"SET LOCAL search_path TO {schema}, public"))
            now = (await conn.execute(text("SELECT now()"))).scalar_one()
            day = now.astimezone(zone).date() - timedelta(days=1)
            start, end = day_bounds(day, zone)
            await conn.execute(
                text("INSERT INTO ih_spaces (id,slug,title) VALUES (:space,'demo','demo')"),
                {"space": scope.space_id},
            )
            await conn.execute(
                text("INSERT INTO ih_services(name, title, synced_at) VALUES ('fake_tg','Test',now())")
            )
            await conn.execute(
                text("""
                INSERT INTO ih_identities (id, space_id, service, external_ref, normalized_ref, lifecycle,
                    standing, auth_state, availability, error_score, fencing_seq, event_seq)
                VALUES (:id, :space, 'fake_tg', :ref, :ref, 'ready', 'good',
                        'authenticated', 'available', 0,0,0)
                """),
                [{"space": scope.space_id, "id": i, "ref": str(i)} for i in (a, b, c)],
            )
            await conn.execute(
                text("""
                INSERT INTO ih_events(event_id,type,severity,space_id,service,identity_id,actor,external,
                                      occurred_at,data)
                VALUES (gen_random_uuid(),:kind,'info',:space,:service,:identity,'test',true,:moment,
                        jsonb_build_object('key',CAST(:slot AS text),'from',CAST(:src AS text),
                                           'to',CAST(:dst AS text),'auth',CAST(:initial AS text)))
                """),
                [
                    {
                        "kind": kind,
                        "space": scope.space_id,
                        "service": service,
                        "identity": identity,
                        "slot": slot,
                        "src": src,
                        "dst": dst,
                        "moment": at,
                        "initial": initial,
                    }
                    for kind, identity, service, slot, src, dst, at, initial in [
                        (
                            7,
                            a,
                            "fake_tg",
                            "default",
                            "logging_in",
                            "authenticated",
                            start + timedelta(hours=3),
                            None,
                        ),
                        (7, a, "fake_tg", "default", "logging_in", "authenticated", start, None),
                        (
                            7,
                            a,
                            "fake_tg",
                            "default",
                            "session_invalid",
                            "authenticated",
                            start + timedelta(hours=7),
                            None,
                        ),
                        (7, a, "fake_tg", "default", "authenticated", "session_invalid", end, None),
                        (
                            7,
                            b,
                            "fake_tg",
                            "default",
                            "logging_in",
                            "authenticated",
                            start + timedelta(hours=1),
                            None,
                        ),
                        (1, b, "fake_tg", None, None, None, start - timedelta(days=2), "authenticated"),
                        (7, c, "fake_tg", "backup", "logging_in", "authenticated", start, None),
                        (7, c, "other", "default", "logging_in", "authenticated", start, None),
                        (7, c, "fake_tg", None, None, None, start, None),
                        (18, c, "fake_tg", None, None, None, start, None),
                        (18, c, "fake_tg", None, None, None, start, None),
                    ]
                ],
            )
        await migrate(engine, db_schema=schema)
        async with engine.connect() as conn:
            result = await conn.execute(text(f"SELECT id,first_authenticated_at FROM {schema}.ih_identities"))
            assert dict(result.tuples().all()) == {a: start, b: start - timedelta(days=2), c: None}

        target = engine.execution_options()
        await migrate_reports(target)
        await migrate_reports(target)
        collector = Collector(engine, target, schema=schema, scopes=(scope,), auth_day_zone=zone.key)
        assert await read_auth_day(target, scope, day, zone.key) is None
        with pytest.raises(ValueError, match="outside"):
            await collector.collect_day(scope, day + timedelta(days=1))
        for once in (True, False):
            if once:
                assert await collector.collect_yesterday() == day
                async with target.connect() as conn:
                    assert (
                        await conn.scalar(
                            text("SELECT count(*) FROM analytics.coverage WHERE space_id=:id"),
                            {"id": scope.space_id},
                        )
                        == 0
                    )
            else:
                assert await collector.collect_day(scope, day)
            data = await read_auth_day(target, scope, day, zone.key)
            assert data is not None
            assert data.counts == {
                "logging_in->authenticated": {"events": 3, "accounts": 2},
                "session_invalid->authenticated": {"events": 1, "accounts": 1},
                "*->authenticated": {"events": 4, "accounts": 2},
                "login.failed": {"events": 2, "accounts": 1},
                "first_authenticated": {"events": 1, "accounts": 1},
            }
        assert await read_auth_day(target, scope, day, "UTC") is None
        async with engine.begin() as conn:
            await conn.execute(text(f"DELETE FROM {schema}.ih_events"))
            assert (
                await conn.scalar(text(f"SELECT count(first_authenticated_at) FROM {schema}.ih_identities"))
                == 2
            )
            await conn.execute(
                text("UPDATE analytics.auth_daily SET day=day-1 WHERE space_id=:id"), {"id": scope.space_id}
            )
        await purge(target, "24h")
        assert await read_auth_day(target, scope, day - timedelta(days=1), zone.key) is None
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            if await conn.scalar(text("SELECT to_regclass('analytics.auth_daily') IS NOT NULL")):
                await conn.execute(
                    text("DELETE FROM analytics.auth_daily WHERE space_id=:space"), {"space": scope.space_id}
                )
