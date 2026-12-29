"""Final integration checks. Requires an isolated PostgreSQL test database."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub.analytics.collector import Collector
from identity_hub.analytics.model import HOUR, Scope, floor_hour
from identity_hub.analytics.schema import migrate as migrate_reports
from identity_hub.analytics.storage import publish, read_report
from identity_hub.postgres.migrate import migrate
from identity_hub.postgres.store import HISTORY, PROXY_ALLOCATIONS, _with_document

pytestmark = pytest.mark.pg


async def test_pack_old_and_new_documents_in_nondefault_schema(engine: AsyncEngine) -> None:
    schema = "ih_storage_" + uuid4().hex
    space = uuid4()
    try:
        await migrate(engine, db_schema=schema, revision="0056")
        async with engine.begin() as conn:
            await conn.execute(text(f"SET LOCAL search_path TO {schema}, public"))
            await conn.execute(
                text("INSERT INTO ih_spaces (id,slug,title) VALUES (:id,'demo','demo')"), {"id": space}
            )
            await conn.execute(
                text("""
                INSERT INTO ih_lease_history
                (lease_id,space_id,identity_id,token,fencing,pool,holder,succeeded,failed,proxy_request,released_at)
                SELECT gen_random_uuid(),:id,gen_random_uuid(),gen_random_uuid(),1,'p','w',0,0,
                       jsonb_build_object('version',1),CASE WHEN n=1 THEN now() END
                FROM generate_series(1,2) n
            """),
                {"id": space},
            )
            await conn.execute(
                text("""
                INSERT INTO ih_proxy_allocations (id,space_id,identity_id,proxy_id,state,policy,ended_at)
                VALUES (gen_random_uuid(),:id,gen_random_uuid(),gen_random_uuid(),'released',
                        jsonb_build_object('version',1),now())
            """),
                {"id": space},
            )
            await conn.execute(
                text("""
                INSERT INTO ih_event_cursors (consumer,last_id) VALUES ('stats-rollups',0),('essential',0)
            """)
            )
            await conn.execute(
                text("""
                INSERT INTO ih_events (event_id,type,severity,space_id,actor,external)
                VALUES (gen_random_uuid(),'identity.updated','info',:id,'test',true),
                       (gen_random_uuid(),'identity.secret.revealed','info',:id,'test',true),
                       (gen_random_uuid(),'proxy.secret.revealed','info',:id,'test',true)
            """),
                {"id": space},
            )
        await migrate(engine, db_schema=schema)
        async with engine.begin() as conn:
            await conn.execute(text(f"SET LOCAL search_path TO {schema}, public"))
            assert (await conn.execute(text("SELECT consumer FROM ih_event_cursors"))).scalars().all() == [
                "essential"
            ]
            codes = await conn.execute(text("SELECT type FROM ih_events ORDER BY type"))
            assert list(codes.scalars()) == [3, 69, 70]
            assert await conn.scalar(text("SELECT count(proxy_request) FROM ih_lease_history")) == 1
            await conn.execute(
                text("UPDATE ih_lease_history SET released_at=now() WHERE released_at IS NULL")
            )
            assert await conn.scalar(text("SELECT count(proxy_request) FROM ih_lease_history")) == 0
            assert (
                await conn.scalar(text("SELECT count(DISTINCT proxy_request_id) FROM ih_lease_history")) == 1
            )
            assert await conn.scalar(text("SELECT count(*) FROM ih_proxy_documents")) == 2
            for table, column, expected in ((HISTORY, "proxy_request", 2), (PROXY_ALLOCATIONS, "policy", 1)):
                rows = (await conn.execute(select(*_with_document(table, column)))).mappings()
                assert [row[column] for row in rows] == [{"version": 1}] * expected
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))


async def test_committed_groups_and_stale_attempt(db: AsyncEngine) -> None:
    scope = Scope(uuid4(), "svc")
    await migrate_reports(db)
    async with db.begin() as conn:
        now = (await conn.execute(text("SELECT now()"))).scalar_one()
        start = floor_hour(now) - HOUR
        await conn.execute(
            text("INSERT INTO ih_spaces (id,slug,title) VALUES (:id,'test-hour','test-hour')"),
            {"id": scope.space_id},
        )
        await conn.execute(
            text("""
            INSERT INTO ih_events (event_id,type,severity,space_id,service,actor,external,occurred_at)
            VALUES (gen_random_uuid(),3,'info',:id,'svc','test',true,:start)
        """),
            {"id": scope.space_id, "start": start},
        )
    target = db.execution_options()
    collector = Collector(db, target, schema="public", scopes=(scope,))
    try:
        assert await collector.collect(scope, start)
        assert await collector.collect(scope, start)
        data = await read_report(target, scope)
        point = next(p for p in data.points if p.start == start)
        assert point.counts == {"event.identity.updated": 1}
        assert not await publish(
            target, scope, "24h", start, 0, now + timedelta(seconds=1), {}, max_pairs=100, max_bytes=268435456
        )
        assert (await read_report(target, scope)).points == data.points
    finally:
        async with db.begin() as conn:
            await conn.execute(
                text("DELETE FROM analytics.coverage WHERE space_id=:id"), {"id": scope.space_id}
            )
