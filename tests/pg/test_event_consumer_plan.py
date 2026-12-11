"""Запросы потребителя событий должны попадать в `ix_ih_events_cursor` (FR-13.5).

Частичный индекс объявлен с предикатом `external`. Условие `external IS TRUE` PostgreSQL с ним
не сопоставляет, а курсор, присоединённый подзапросом, не становится границей поиска по индексу.
В обоих случаях каждый опрос читает весь журнал.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub import IdentityHub, SpaceHandle
from identity_hub.events import Event, EventDraft

pytestmark = pytest.mark.pg


async def _plan(engine: AsyncEngine, statement: str, parameters: Any) -> str:
    async with engine.connect() as conn:
        # на маленькой таблице планировщик вправе выбрать seq scan; проверяется применимость индекса
        await conn.exec_driver_sql("SET LOCAL enable_seqscan = off")
        rows = await conn.exec_driver_sql(f"EXPLAIN {statement}", parameters)
        return "\n".join(row[0] for row in rows)


async def test_consumer_queries_search_cursor_index(
    hub: IdentityHub, space: SpaceHandle, db: AsyncEngine
) -> None:
    for n in range(3):
        async with space._tx(own=True) as tx:
            await space._emit(tx, EventDraft("identity.updated", actor="test", data={"n": n}))

    async def take_one(events: list[Event]) -> int:
        return 1

    assert await hub._store.process_events("plan", take_one, limit=100) == 1

    captured: list[tuple[str, Any]] = []

    def capture(conn: Any, cursor: Any, statement: str, parameters: Any, *args: Any) -> None:
        if statement.startswith("SELECT") and "ih_events" in statement:
            captured.append((statement, parameters))

    sa_event.listen(db.sync_engine, "before_cursor_execute", capture)
    try:
        assert await hub._store.process_events("plan", take_one, limit=100) == 1
    finally:
        sa_event.remove(db.sync_engine, "before_cursor_execute", capture)

    assert len(captured) == 2  # самое старое событие и пачка после курсора
    oldest, batch = [await _plan(db, statement, parameters) for statement, parameters in captured]

    assert "ix_ih_events_cursor" in oldest, oldest
    assert "ix_ih_events_cursor" in batch, batch
    index_cond = next(line for line in batch.splitlines() if "Index Cond" in line)
    assert "ROW(" in index_cond, batch  # курсор ограничивает поиск, а не фильтрует прочитанное
