"""LH1.1: миграция 0049 — строка `ih_leases` на держателя (`D-354`, `D-356`)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from identity_hub.postgres.migrate import alembic_config, migrate

pytestmark = pytest.mark.pg


@pytest.fixture
async def holders_schema(db: AsyncEngine) -> AsyncIterator[str]:
    name = f"ih_lh_{uuid4().hex[:10]}"
    yield name
    async with db.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))


async def _identity(conn: AsyncConnection, schema: str, space: UUID, ref: str) -> UUID:
    identity = uuid4()
    await conn.execute(
        text(
            f'INSERT INTO "{schema}".ih_identities '
            "(id, space_id, service, external_ref, normalized_ref, lifecycle, standing, auth_state, "
            "availability, error_score, fencing_seq, event_seq) "
            "VALUES (:id, :space, 'svc', :ref, :ref, 'ready', 'good', 'authenticated', "
            "'available', 0, 1, 0)"
        ),
        {"id": identity, "space": space, "ref": ref},
    )
    return identity


async def _history(
    conn: AsyncConnection, schema: str, space: UUID, identity: UUID, *, released: bool = False
) -> tuple[UUID, UUID]:
    lease, token = uuid4(), uuid4()
    await conn.execute(
        text(
            f'INSERT INTO "{schema}".ih_lease_history '
            "(lease_id, space_id, identity_id, token, fencing, pool, holder, succeeded, failed, "
            "released_at, end_reason) "
            "VALUES (:lease, :space, :id, :token, 1, 'p', 'w', 0, 0, :released_at, :reason)"
        ),
        {
            "lease": lease,
            "space": space,
            "id": identity,
            "token": token,
            "released_at": datetime.now(UTC) if released else None,
            "reason": "released" if released else None,
        },
    )
    return lease, token


async def _lease_row(
    conn: AsyncConnection,
    schema: str,
    space: UUID,
    identity: UUID,
    lease: UUID,
    token: UUID,
    *,
    live: bool = True,
    exclusive: bool | None = None,
) -> None:
    shift = timedelta(minutes=5) if live else timedelta(minutes=-5)
    columns = "identity_id, space_id, lease_id, token, fencing, pool, holder, expires_at"
    values = ":id, :space, :lease, :token, 1, 'p', 'w', :until"
    params: dict[str, Any] = {
        "id": identity,
        "space": space,
        "lease": lease,
        "token": token,
        "until": datetime.now(UTC) + shift,
    }
    if exclusive is not None:
        columns, values = f"{columns}, exclusive", f"{values}, :exclusive"
        params["exclusive"] = exclusive
    await conn.execute(text(f'INSERT INTO "{schema}".ih_leases ({columns}) VALUES ({values})'), params)


async def _seed(conn: AsyncConnection, schema: str) -> UUID:
    space = uuid4()
    await conn.execute(text(f"INSERT INTO \"{schema}\".ih_services (name, title) VALUES ('svc', 'Svc')"))
    await conn.execute(
        text(f"INSERT INTO \"{schema}\".ih_spaces (id, slug, title) VALUES (:id, 's', 'S')"), {"id": space}
    )
    return space


async def test_upgrade_keeps_live_leases_and_closes_rowless_history(
    db: AsyncEngine, holders_schema: str
) -> None:
    schema = holders_schema
    await migrate(db, db_schema=schema, revision="0048")
    async with db.begin() as conn:
        space = await _seed(conn, schema)
        held = await _identity(conn, schema, space, "held")
        released = await _identity(conn, schema, space, "released")
        shared = await _identity(conn, schema, space, "shared")
        live_lease, live_token = await _history(conn, schema, space, held)
        await _lease_row(conn, schema, space, held, live_lease, live_token)
        # release прежнего кода оставлял строку аренды до следующего захвата
        done_lease, done_token = await _history(conn, schema, space, released, released=True)
        await _lease_row(conn, schema, space, released, done_lease, done_token, live=False)
        # shared-аренды прежней модели: строки нет, история открыта — в том числе брошенная
        shared_first, _ = await _history(conn, schema, space, shared)
        shared_second, _ = await _history(conn, schema, space, shared)

    await migrate(db, db_schema=schema)

    async with db.connect() as conn:
        rows = (
            await conn.execute(text(f'SELECT lease_id, identity_id, exclusive FROM "{schema}".ih_leases'))
        ).all()
        assert [tuple(row) for row in rows] == [(live_lease, held, True)]
        history = {
            row.lease_id: (row.released_at is not None, row.end_reason)
            for row in await conn.execute(
                text(f'SELECT lease_id, released_at, end_reason FROM "{schema}".ih_lease_history')
            )
        }
        assert history == {
            live_lease: (False, None),
            done_lease: (True, "released"),
            shared_first: (True, "lost"),
            shared_second: (True, "lost"),
        }
        options = (
            await conn.execute(
                text(
                    "SELECT c.reloptions FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = :schema AND c.relname = 'ih_leases'"
                ),
                {"schema": schema},
            )
        ).scalar_one()
        assert "fillfactor=70" in options  # heartbeat остаётся HOT (0021)
        assert "autovacuum_vacuum_scale_factor=0.02" in options
        assert "autovacuum_vacuum_threshold=200" in options


async def test_account_holds_many_rows_but_one_exclusive(db: AsyncEngine, holders_schema: str) -> None:
    schema = holders_schema
    await migrate(db, db_schema=schema)
    async with db.begin() as conn:
        space = await _seed(conn, schema)
        identity = await _identity(conn, schema, space, "box")
        for _ in range(3):
            lease, token = await _history(conn, schema, space, identity)
            await _lease_row(conn, schema, space, identity, lease, token, exclusive=False)
    first, second = await _other_account_leases(db, schema, space)
    async with db.begin() as conn:
        await _lease_row(conn, schema, space, first[0], first[1], first[2], exclusive=True)
    with pytest.raises(IntegrityError, match="uq_ih_leases_exclusive"):
        async with db.begin() as conn:
            await _lease_row(conn, schema, space, second[0], second[1], second[2], exclusive=True)


async def _other_account_leases(
    db: AsyncEngine, schema: str, space: UUID
) -> tuple[tuple[UUID, UUID, UUID], tuple[UUID, UUID, UUID]]:
    async with db.begin() as conn:
        identity = await _identity(conn, schema, space, "solo")
        first = await _history(conn, schema, space, identity)
        second = await _history(conn, schema, space, identity)
    return (identity, *first), (identity, *second)


async def test_downgrade_refuses_live_non_exclusive_lease(db: AsyncEngine, holders_schema: str) -> None:
    schema = holders_schema
    await migrate(db, db_schema=schema, revision="0049")  # 0050 с данными не откатывается
    async with db.begin() as conn:
        space = await _seed(conn, schema)
        identity = await _identity(conn, schema, space, "box")
        live_lease, live_token = await _history(conn, schema, space, identity)
        await _lease_row(conn, schema, space, identity, live_lease, live_token, exclusive=False)
        stale_lease, stale_token = await _history(conn, schema, space, identity)
        await _lease_row(conn, schema, space, identity, stale_lease, stale_token, live=False, exclusive=False)
        owner = await _identity(conn, schema, space, "owner")
        own_lease, own_token = await _history(conn, schema, space, owner)
        await _lease_row(conn, schema, space, owner, own_lease, own_token, exclusive=True)

    with pytest.raises(RuntimeError, match="drain live leases before downgrade"):
        async with db.begin() as conn:
            await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0048"))

    async with db.begin() as conn:
        await conn.execute(
            text(
                f'UPDATE "{schema}".ih_leases SET expires_at = now() - make_interval(secs => 1) '
                "WHERE lease_id = :id"
            ),
            {"id": live_lease},
        )
        await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0048"))

    async with db.connect() as conn:
        assert (
            await conn.execute(text(f'SELECT version_num FROM "{schema}".ih_alembic_version'))
        ).scalar_one() == "0048"
        # эксклюзивная аренда пережила откат; просроченные неэксклюзивные закрыты как истёкшие
        assert (await conn.execute(text(f'SELECT lease_id FROM "{schema}".ih_leases'))).scalars().all() == [
            own_lease
        ]
        ended = {
            row.lease_id: row.end_reason
            for row in await conn.execute(
                text(f'SELECT lease_id, end_reason FROM "{schema}".ih_lease_history')
            )
        }
        assert ended == {live_lease: "expired", stale_lease: "expired", own_lease: None}
        primary_key = (
            await conn.execute(
                text(
                    "SELECT a.attname FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey) "
                    "WHERE i.indisprimary AND n.nspname = :schema AND c.relname = 'ih_leases'"
                ),
                {"schema": schema},
            )
        ).scalar_one()
        assert primary_key == "identity_id"
