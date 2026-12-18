"""BN5.2: журнал полей на PostgreSQL — запросы импорта, план очистки, read-схема."""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub import IdentityHub, ImportRecord
from identity_hub.hub import SpaceHandle
from tests.fixtures.field_history import LEVEL, NICKNAME, register_ledger

pytestmark = pytest.mark.pg


def _records(prefix: str, count: int) -> list[ImportRecord]:
    return [
        ImportRecord(
            f"{prefix}{index:05d}",
            profile={"nickname": f"n{index}", "level": index + 1},
            attributes={"rating": "1.5"},
        )
        for index in range(count)
    ]


async def test_import_writes_initial_rows_without_extra_queries(
    hub: IdentityHub, db: AsyncEngine, space: SpaceHandle
) -> None:
    await register_ledger(hub)
    statements: list[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement)

    await space.imports.run(service="ledger", records=_records("warm", 2), actor="test")  # прогрев
    event.listen(db.sync_engine, "before_cursor_execute", capture)
    try:
        await space.imports.run(service="ledger", records=_records("few", 2), actor="test")
        few = len(statements)
        report = await space.imports.run(
            service="ledger", records=_records("many", 40), batch_size=100, actor="test"
        )
        many = len(statements) - few
    finally:
        event.remove(db.sync_engine, "before_cursor_execute", capture)

    assert len(report.created) == 40
    journal = [statement for statement in statements if "INSERT INTO ih_field_changes" in statement]
    assert len(journal) == 2, journal  # по одному запросу на пачку
    assert many <= few + 4, f"пачка 40 записей: {many} запросов против {few} на 2"
    async with db.connect() as conn:
        rows = await conn.execute(
            text("SELECT field, count(*) FROM ih_field_changes WHERE kind = 'initial' GROUP BY field")
        )
        counts = {field: count for field, count in rows}
    assert counts == {NICKNAME: 44, LEVEL: 44, "attributes.rating": 44}


async def test_cleanup_uses_indexes(hub: IdentityHub, db: AsyncEngine, space: SpaceHandle) -> None:
    """Ни один запрос очистки журнала не читает таблицу целиком."""
    ref = await space.ref()
    async with db.begin() as conn:
        # свежие строки пяти полей: удалять нечего, но Seq Scan по такой таблице был бы заметен
        await conn.execute(
            text(
                """INSERT INTO ih_field_changes (space_id, service, identity_id, field, kind, new_num, actor)
                    SELECT :space, 'ledger', gen_random_uuid(), 'profile.f' || (g % 5), 'initial', g, 'seed'
                    FROM generate_series(1, 5000) g"""
            ),
            {"space": ref.id},
        )
        await conn.execute(text("ANALYZE ih_field_changes"))
    captured: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_rest: Any) -> None:
        captured.append((statement, parameters))

    event.listen(db.sync_engine, "before_cursor_execute", capture)
    try:
        counts = await hub._store.cleanup_maintenance(
            {"field_changes": timedelta(hours=1)}, frozenset({"field_changes"})
        )
    finally:
        event.remove(db.sync_engine, "before_cursor_execute", capture)

    assert counts == {"field_changes": 0}
    journal = [
        (statement, parameters) for statement, parameters in captured if "ih_field_changes" in statement
    ]
    assert sum("DELETE" in statement for statement, _ in journal) == 5  # по запросу на поле
    async with db.connect() as conn:
        for statement, parameters in journal:
            rows = await conn.exec_driver_sql("EXPLAIN " + statement, parameters)
            plan = "\n".join(str(row[0]) for row in rows)
            assert not re.search(r"Seq Scan on ih_field_changes", plan), f"{statement}\n{plan}"


async def test_read_schema_exposes_field_changes(
    hub: IdentityHub, db: AsyncEngine, space: SpaceHandle
) -> None:
    await register_ledger(hub)
    report = await space.imports.run(service="ledger", records=_records("read", 1), actor="test")
    identity_id = report.created[0]
    await space.identities.update(identity_id, profile={"level": 3}, actor="sync")
    ref = await space.ref()
    read = hub.read
    stmt = (
        select(read.field_changes.c.kind, read.field_changes.c.delta, read.identities.c.external_ref)
        .join(read.identities, read.identities.c.id == read.field_changes.c.identity_id, isouter=True)
        .where(read.field_changes.c.space_id == ref.id, read.field_changes.c.field == LEVEL)
        .order_by(read.field_changes.c.changed_at, read.field_changes.c.id)
    )
    async with db.connect() as conn:
        rows = [tuple(row) for row in await conn.execute(stmt)]
    assert rows == [("initial", None, "read00000"), ("change", Decimal(2), "read00000")]
