"""Only evidence in the right scope can be converted into current facts."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub.postgres.migrate import migrate

pytestmark = pytest.mark.pg


async def test_entity_facts_backfill(engine: AsyncEngine) -> None:
    schema = "ih_facts_" + uuid4().hex
    start = datetime(2026, 1, 1, tzinfo=UTC)
    ids = {k: uuid4() for k in ("space", "account", "other", "proxy", "explicit", "lease")}
    try:
        await migrate(engine, db_schema=schema, revision="0064")
        async with engine.begin() as conn:
            await conn.execute(text(f"SET LOCAL search_path TO {schema}, public"))
            for statement in (
                "INSERT INTO ih_spaces (id,slug,title) VALUES (:space,'test','Test')",
                "INSERT INTO ih_services(name,title,synced_at) VALUES ('svc','Test',now())",
                """INSERT INTO ih_identities (id,space_id,service,external_ref,normalized_ref,
                         lifecycle,standing,auth_state,availability,error_score,fencing_seq,event_seq)
                   VALUES (:account,:space,'svc','a','a','ready','good','authenticated','available',0,0,0),
                          (:other,:space,'svc','b','b','ready','good','authenticated','available',0,0,0)""",
                """INSERT INTO ih_region_states(identity_id,space_id,region,key,state,change_source,version)
                   VALUES (:account,:space,'auth','default','authenticated','command',1),
                          (:account,:space,'auth','backup','session_invalid','command',1),
                          (:other,:space,'auth','default','authenticated','command',1)""",
                """INSERT INTO ih_lease_history(lease_id,space_id,identity_id,proxy_id,token,fencing,
                         pool,holder,succeeded,failed,released_at)
                   VALUES (:lease,:space,:account,:proxy,gen_random_uuid(),1,'g','test',0,0,now())""",
            ):
                await conn.execute(text(statement), ids)
            await conn.execute(
                text("""
                INSERT INTO ih_events(event_id,type,severity,space_id,service,identity_id,actor,
                                      external,occurred_at,data,lease_id,proxy_id)
                VALUES (gen_random_uuid(),:kind,'info',:space,:service,:identity,'test',true,:moment,
                        CAST(:data AS jsonb),:lease,:proxy)
            """),
                [
                    dict(
                        kind=kind,
                        space=ids["space"],
                        service=service,
                        identity=ids[account],
                        moment=start + timedelta(hours=i),
                        data=data,
                        lease=ids["lease"] if kind == 18 else None,
                        proxy=ids["explicit"] if explicit else None,
                    )
                    for i, (kind, account, service, data, explicit) in enumerate(
                        [
                            (1, "account", "svc", '{"auth":"authenticated","lifecycle":"draft"}', False),
                            (4, "account", "svc", '{"from":"draft","to":"ready"}', False),
                            (
                                7,
                                "account",
                                "svc",
                                '{"key":"default","from":"authenticated","to":"session_invalid"}',
                                False,
                            ),
                            (
                                7,
                                "account",
                                "svc",
                                '{"key":"default","from":"session_invalid","to":"authenticated"}',
                                False,
                            ),
                            (
                                7,
                                "account",
                                "svc",
                                '{"key":"default","from":"authenticated","to":"authenticated"}',
                                False,
                            ),
                            (
                                7,
                                "account",
                                "svc",
                                '{"key":"backup","from":"no_session","to":"session_invalid"}',
                                False,
                            ),
                            (1, "other", "elsewhere", '{"auth":"authenticated","lifecycle":"ready"}', False),
                            (1, "other", "svc", "{}", False),
                            (18, "account", "svc", "{}", False),
                            (18, "other", "svc", "{}", False),
                            (18, "account", "svc", "{}", True),
                            (13, "account", "svc", '{"from":"cooling","to":"available"}', False),
                        ]
                    )
                ],
            )
        await migrate(engine, db_schema=schema)
        async with engine.begin() as conn:
            await conn.execute(text(f"SET LOCAL search_path TO {schema}, public"))
            rows = await conn.execute(text("SELECT id,lifecycle_changed_at FROM ih_identities"))
            assert dict(rows.all()) == {ids["account"]: start + timedelta(hours=1), ids["other"]: None}
            rows = await conn.execute(text("SELECT id, availability_changed_at FROM ih_identities"))
            assert dict(rows.all()) == {ids["account"]: start + timedelta(hours=11), ids["other"]: None}
            states = await conn.execute(
                text("""
                SELECT identity_id,key,last_authenticated_at,last_session_invalid_at
                FROM ih_region_states
            """)
            )
            assert {(i, k): (a, b) for i, k, a, b in states} == {
                (ids["account"], "default"): (start + timedelta(hours=3), start + timedelta(hours=2)),
                (ids["account"], "backup"): (None, start + timedelta(hours=5)),
                (ids["other"], "default"): (None, None),
            }
            failures = await conn.execute(
                text("SELECT proxy_id FROM ih_events WHERE type=18 ORDER BY occurred_at")
            )
            assert failures.scalars().all() == [ids["proxy"], None, ids["explicit"]]
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
