"""F4.1b: чистка идёт пачками в отдельных транзакциях и по индексам (R2-D10)."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub import IdentityHub, SpaceHandle
from identity_hub.postgres.store import _CleanupBatch

pytestmark = pytest.mark.pg

KEEP = timedelta(days=3650)
RETENTION = dict.fromkeys(
    (
        "events",
        "lease_history",
        "lease_logs",
        "deliveries",
        "operation_keys",
        "import_runs",
        "provider_operations",
        "closed_challenges",
    ),
    KEEP,
)
CATEGORIES = frozenset(
    {
        "quota_windows",
        "operation_keys",
        "lease_logs",
        "lease_history",
        "webhook_deliveries",
        "notifications",
        "events",
        "import_runs",
        "provider_operations",
        "closed_challenges",
    }
)
N = 5000
# свежие строки: чистке удалять нечего, но таблицы достаточно велики, чтобы Seq Scan был заметен
SEED = [
    f"""INSERT INTO ih_identities (id, space_id, service, external_ref, normalized_ref, lifecycle, standing,
            auth_state, availability, error_score, fencing_seq, event_seq)
        SELECT gen_random_uuid(), :space, 'fake_tg', 'ref-' || g, 'ref-' || g, 'ready', 'good',
            'authenticated', 'available', 0, 0, 0 FROM generate_series(1, {N}) g""",
    # окно следующего часа: окно текущего истекает, если прогон пересекает границу часа
    """INSERT INTO ih_quota_usage (identity_id, kind, window_seconds, window_start, space_id, used)
        SELECT id, 'op', w, date_trunc('hour', now()) + interval '1 hour', space_id, 1
        FROM ih_identities, (VALUES (3600), (86400)) v(w)""",
    f"""INSERT INTO ih_operation_keys (namespace, key, space_id, operation, fingerprint_version, attempt,
            expires_at)
        SELECT 'ns', 'k' || g, :space, 'op', 1, 1, now() + interval '1 day' FROM generate_series(1, {N}) g""",
    f"""INSERT INTO ih_lease_logs (lease_id, identity_id, space_id, ts, level, message)
        SELECT gen_random_uuid(), gen_random_uuid(), :space, now(), 20, 'm' FROM generate_series(1, {N}) g""",
    f"""INSERT INTO ih_lease_history (lease_id, space_id, identity_id, token, fencing, pool, holder,
            succeeded, failed, acquired_at, released_at, end_reason)
        SELECT gen_random_uuid(), :space, gen_random_uuid(), gen_random_uuid(), 1, 'p', 'h', 0, 0,
            now() - interval '1 minute', now(), 'released' FROM generate_series(1, {N}) g""",
    f"""INSERT INTO ih_events (event_id, type, severity, space_id, actor, external)
        SELECT gen_random_uuid(), 3, 'info', :space, 'a', true
        FROM generate_series(1, {N}) g""",
    f"""INSERT INTO ih_event_cursors (consumer, last_id)
        SELECT 'perf-' || g, g FROM generate_series(1, {N}) g""",
    """INSERT INTO ih_webhook_deliveries (endpoint_id, event_id, status, attempt)
        SELECT (SELECT id FROM ih_webhook_endpoints), event_id, 'succeeded', 1 FROM ih_events""",
    """INSERT INTO ih_notification_channels (id, space_id, kind, title, config, enabled, payload)
        VALUES (gen_random_uuid(), :space, 'telegram', 't', '{}', true, '{}')""",
    """INSERT INTO ih_notification_rules (id, space_id, channel_id, name, enabled, event_types, min_severity,
            created_by)
        SELECT gen_random_uuid(), :space, id, 'r', true, '{*}', 'info', 'a' FROM ih_notification_channels""",
    """INSERT INTO ih_notifications (rule_id, channel_id, event_ids, status, attempt, scheduled_at, sent_at)
        SELECT r.id, r.channel_id, ARRAY[e.event_id], 'succeeded', 1, now(), now()
        FROM ih_notification_rules r, ih_events e""",
    f"""INSERT INTO ih_import_runs (id, space_id, service, actor, source, state, finished_at)
        SELECT gen_random_uuid(), :space, 'fake_tg', 'a', 's', 'succeeded', now()
        FROM generate_series(1, {N}) g""",
    """INSERT INTO ih_provider_operations (id, space_id, identity_id, kind, state, finished_at)
        SELECT gen_random_uuid(), space_id, id, 'probe:auth', 'succeeded', now() FROM ih_identities""",
    """INSERT INTO ih_challenges (id, identity_id, space_id, kind, hint, context_payload, resolved_at)
        SELECT gen_random_uuid(), id, space_id, 'sms', 'h', '{}'::jsonb, now() FROM ih_identities""",
    "ANALYZE ih_identities, ih_quota_usage, ih_operation_keys, ih_lease_logs, ih_lease_history, ih_events",
    "ANALYZE ih_event_cursors",
    "ANALYZE ih_webhook_deliveries, ih_notifications, ih_import_runs, ih_provider_operations",
    "ANALYZE ih_challenges",
]


async def test_cleanup_statements_use_indexes(hub: IdentityHub, space: SpaceHandle, db: AsyncEngine) -> None:
    """Ни один запрос чистки не читает таблицу целиком."""
    ref = await space.ref()
    await space.webhooks.create(
        url="https://hooks.example.test/plans", secret=SecretStr("s"), event_types=["identity.updated"]
    )
    async with db.begin() as conn:
        for statement in SEED:
            await conn.execute(text(statement), {"space": ref.id} if ":space" in statement else {})
    captured: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_rest: Any) -> None:
        captured.append((statement, parameters))

    event.listen(db.sync_engine, "before_cursor_execute", capture)
    try:
        counts = await hub._store.cleanup_maintenance(RETENTION, CATEGORIES)
    finally:
        event.remove(db.sync_engine, "before_cursor_execute", capture)

    assert counts.keys() == CATEGORIES and not any(counts.values())
    deletes = [(statement, parameters) for statement, parameters in captured if "DELETE" in statement]
    tables = {statement.split("DELETE FROM ")[1].split()[0] for statement, _ in deletes}
    assert tables >= {
        "ih_quota_usage",
        "ih_operation_keys",
        "ih_lease_logs",
        "ih_lease_history",
        "ih_webhook_deliveries",
        "ih_notifications",
        "ih_events",
        "ih_import_runs",
        "ih_provider_operations",
        "ih_challenges",
    }
    async with db.connect() as conn:
        for statement, parameters in captured:
            if "set_config" in statement or "FROM ih_spaces" in statement:
                continue  # список пространств — справочник из нескольких строк
            rows = await conn.exec_driver_sql("EXPLAIN " + statement, parameters)
            plan = "\n".join(str(row[0]) for row in rows)
            scanned = set(re.findall(r"Seq Scan on (\w+)", plan))
            if scanned and not scanned & tables:
                # Таблицу, которую тест не наполнял, планировщик читает последовательно, если
                # autovacuum успел записать ей «0 страниц»: индекс ради нуля строк не нужен. Это
                # зависит от времени прогона, а не от схемы, поэтому пригодность индекса для неё
                # проверяется без оценки стоимости. Наполненные таблицы — по обычному плану.
                await conn.exec_driver_sql("SET enable_seqscan = off")
                rows = await conn.exec_driver_sql("EXPLAIN " + statement, parameters)
                await conn.exec_driver_sql("RESET enable_seqscan")
                plan = "\n".join(str(row[0]) for row in rows)
            assert "Seq Scan" not in plan, f"{statement}\n{plan}"


async def test_closed_cycles_with_tied_times_and_unrelated_events(
    hub: IdentityHub, space: SpaceHandle, db: AsyncEngine
) -> None:
    """A lease page can produce several event pages. Recheck ownership on each."""
    ref = await space.ref()
    async with db.begin() as conn:
        await conn.execute(
            text(
                """INSERT INTO ih_lease_history (lease_id, space_id, identity_id, token, fencing, pool,
                        holder, succeeded, failed, acquired_at, released_at, end_reason)
                   SELECT gen_random_uuid(), :space, gen_random_uuid(), gen_random_uuid(), 1, 'p', 'h',
                          0, 0, now() - interval '3 days', now() - interval '2 days', 'released'
                   FROM generate_series(1, 5)"""
            ),
            {"space": ref.id},
        )
        await conn.execute(
            text(
                """INSERT INTO ih_events (event_id, type, severity, space_id, identity_id, lease_id,
                        actor, external, occurred_at)
                   SELECT gen_random_uuid(), kind, 'info', space_id,
                          CASE WHEN mismatch THEN gen_random_uuid() ELSE identity_id END,
                          lease_id, 'test', false, released_at
                   FROM ih_lease_history CROSS JOIN (VALUES (58, false), (59, false), (58, true),
                        (60, false)) AS events(kind, mismatch) WHERE space_id = :space"""
            ),
            {"space": ref.id},
        )
    settings = {**RETENTION, "completed_work": timedelta(days=1)}
    groups = frozenset({"lease_history", "events"})
    counts = await hub._store.cleanup_maintenance(settings, groups, batch_size=2)
    assert counts == {"events": 10, "lease_history": 0}
    assert not any((await hub._store.cleanup_maintenance(settings, groups, batch_size=2)).values())
    async with db.connect() as conn:
        rows = await conn.execute(
            text(
                """SELECT type, e.identity_id = h.identity_id, count(*)
                   FROM ih_events e JOIN ih_lease_history h USING (lease_id)
                   WHERE e.space_id = :space GROUP BY 1, 2 ORDER BY 1"""
            ),
            {"space": ref.id},
        )
        assert rows.all() == [(58, False, 5), (60, True, 5)]


async def test_released_page_skips_fully_referenced_prefix(
    hub: IdentityHub, space: SpaceHandle, db: AsyncEngine
) -> None:
    ref = await space.ref()
    async with db.begin() as conn:
        await conn.execute(
            text(
                """INSERT INTO ih_proxy_allocations (
                       id, space_id, identity_id, proxy_id, state, created_at, updated_at, ended_at)
                   SELECT gen_random_uuid(), :space, gen_random_uuid(), gen_random_uuid(),
                          'released', now() - interval '3 days', now() - interval '2 days',
                          now() - interval '2 days' FROM generate_series(1, 5)"""
            ),
            {"space": ref.id},
        )
        await conn.execute(
            text(
                """INSERT INTO ih_lease_history (
                       lease_id, space_id, identity_id, token, fencing, pool, holder, succeeded, failed,
                       proxy_id, proxy_allocation_id)
                   SELECT gen_random_uuid(), space_id, identity_id, gen_random_uuid(), 1, 'p', 'h',
                          0, 0, proxy_id, id FROM ih_proxy_allocations WHERE space_id = :space
                   ORDER BY ended_at, id LIMIT 2"""
            ),
            {"space": ref.id},
        )
    settings = {**RETENTION, "released_allocations": timedelta(days=1)}
    groups = frozenset({"proxy_allocations"})
    counts = await hub._store.cleanup_maintenance(settings, groups, batch_size=2)
    assert counts == {"proxy_allocations": 3}
    assert not any((await hub._store.cleanup_maintenance(settings, groups, batch_size=2)).values())
    async with db.connect() as conn:
        result = await conn.scalar(
            text(
                """SELECT count(*) FROM ih_proxy_allocations a JOIN ih_lease_history h
                   ON h.proxy_allocation_id = a.id WHERE a.space_id = :space"""
            ),
            {"space": ref.id},
        )
        assert result == 2


async def test_each_batch_is_its_own_transaction(
    hub: IdentityHub, space: SpaceHandle, db: AsyncEngine
) -> None:
    async with db.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO ih_import_runs (id, space_id, service, actor, source, "
                "state, finished_at) "
                "SELECT gen_random_uuid(), :space, 'fake_tg', 'a', 's', 'succeeded', now() "
                "FROM generate_series(1,5)"
            ),
            {"space": (await space.ref()).id},
        )
    statements: list[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement)

    actions: list[str] = []

    def commit(*_: Any) -> None:
        actions.append("commit")

    def checkin(*_: Any) -> None:
        actions.append("checkin")

    async def pause(batch: _CleanupBatch) -> None:
        assert batch.pause_seconds == 0.05
        actions.append("pause")

    event.listen(db.sync_engine, "before_cursor_execute", capture)
    event.listen(db.sync_engine, "commit", commit)
    event.listen(db.sync_engine, "checkin", checkin)
    try:
        with patch.object(_CleanupBatch, "pause", pause):
            counts = await hub._store.cleanup_maintenance(
                {"import_runs": timedelta(hours=-1)},
                frozenset({"import_runs"}),
                batch_size=2,
                pause_seconds=0.05,
            )
    finally:
        event.remove(db.sync_engine, "before_cursor_execute", capture)
        event.remove(db.sync_engine, "commit", commit)
        event.remove(db.sync_engine, "checkin", checkin)

    assert counts == {"import_runs": 5}
    assert len([statement for statement in statements if "DELETE" in statement]) == 3  # 2 + 2 + 1
    assert actions == ["commit", "checkin", "pause"] * 2 + ["commit", "checkin"]


async def test_claim_skips_delivery_of_missing_event(
    hub: IdentityHub, space: SpaceHandle, db: AsyncEngine
) -> None:
    """Доставка без события (осталась от прежних версий) не захватывается снова и снова."""
    endpoint = await space.webhooks.create(
        url="https://hooks.example.test/orphan", secret=SecretStr("s"), event_types=["identity.updated"]
    )
    async with db.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO ih_webhook_deliveries (endpoint_id, event_id, status, attempt) "
                "VALUES (:endpoint, gen_random_uuid(), 'pending', 0)"
            ),
            {"endpoint": endpoint.id},
        )

    assert await hub._store.claim_webhook_deliveries(limit=10, claim_for=timedelta(seconds=30)) == []

    (delivery,) = await space.webhooks.deliveries(endpoint.id)
    assert delivery.attempt == 0
