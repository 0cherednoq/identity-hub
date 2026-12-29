"""Optional counts for a closed calendar day, kept outside Core."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub.enums import AuthState
from identity_hub.events.catalog import EVENT_CODES

from .model import Scope, Window, hours
from .storage import _check_budget, _lock

DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class AuthDay:
    day: date
    zone: str
    as_of: datetime
    counts: dict[str, dict[str, int]]


def day_bounds(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, zone).astimezone(UTC)
    end = datetime.combine(day + DAY, time.min, zone).astimezone(UTC)
    if start >= end:
        raise ValueError("This calendar date does not exist in the selected timezone")
    return start, end


def _query(schema: str) -> str:
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}", schema):
        raise ValueError("Invalid source schema")
    # Do not sum distinct accounts across hours or across origin states.
    return f"""
        WITH transitions AS (
            SELECT identity_id, data->>'from' AS src, data->>'to' AS dst
            FROM "{schema}".ih_events
            WHERE space_id=:space AND service=:service
              AND occurred_at >= :start AND occurred_at < :end
              AND type={EVENT_CODES["identity.auth.changed"]} AND data->>'key'='default'
              AND data->>'from' = ANY(CAST(:states AS text[]))
              AND data->>'to' = ANY(CAST(:states AS text[]))
              AND data->>'from' <> data->>'to'
        )
        SELECT coalesce(src, '*') || '->' || dst AS name,
               count(*) AS events, count(DISTINCT identity_id) AS accounts
        FROM transitions GROUP BY GROUPING SETS ((src, dst), (dst))
        UNION ALL
        SELECT 'login.failed', count(*), count(DISTINCT identity_id)
        FROM "{schema}".ih_events
        WHERE space_id=:space AND service=:service
          AND occurred_at >= :start AND occurred_at < :end
          AND type={EVENT_CODES["identity.login.failed"]}
        UNION ALL
        SELECT 'first_authenticated', count(*), count(*)
        FROM "{schema}".ih_identities
        WHERE space_id=:space AND service=:service
          AND first_authenticated_at >= :start AND first_authenticated_at < :end
    """


async def collect_auth_day(
    source: AsyncEngine,
    target: AsyncEngine,
    schema: str,
    scope: Scope,
    day: date,
    zone: ZoneInfo,
    window: Window,
    *,
    max_pairs: int,
    max_bytes: int,
) -> bool:
    if source is target:
        raise ValueError("Use independent connection pools")
    start, end = day_bounds(day, zone)
    key = {"space": scope.space_id, "service": scope.service, "day": day, "zone": zone.key}
    async with target.connect() as conn:
        attempt = await conn.scalar(text("SELECT nextval('analytics.attempt')"))
    async with source.begin() as conn:
        await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await conn.execute(text("SET LOCAL statement_timeout = '10s'"))
        as_of: datetime = (await conn.execute(text("SELECT now()"))).scalar_one()
        today = as_of.astimezone(zone).date()
        if not today - DAY * (hours(window) // 24) <= day < today:
            raise ValueError("Day outside the collection window")
        rows = await conn.execute(
            text(_query(schema)), {**key, "start": start, "end": end, "states": list(AuthState)}
        )
        counts = {row.name: {"events": row.events, "accounts": row.accounts} for row in rows if row.events}
    async with target.begin() as conn:
        await _lock(conn)
        await _check_budget(conn, scope, max_pairs, max_bytes)
        result = await conn.execute(
            text("""
                INSERT INTO analytics.auth_daily (space_id, service, day, zone, attempt, as_of, counts)
                SELECT :space, :service, :day, :zone, :attempt, :as_of, CAST(:counts AS jsonb)
                WHERE (now() AT TIME ZONE :zone)::date - CAST(:day AS date) BETWEEN 1 AND :days
                ON CONFLICT (space_id, service, day) DO UPDATE
                SET zone=excluded.zone, attempt=excluded.attempt, as_of=excluded.as_of, counts=excluded.counts
                WHERE analytics.auth_daily.attempt < excluded.attempt
                  AND analytics.auth_daily.as_of <= excluded.as_of
                RETURNING attempt
            """),
            {
                **key,
                "days": hours(window) // 24,
                "attempt": attempt,
                "as_of": as_of,
                "counts": json.dumps(counts),
            },
        )
        return result.scalar_one_or_none() is not None


async def read_auth_day(db: AsyncEngine, scope: Scope, day: date, zone: str = "UTC") -> AuthDay | None:
    """None means missing. Even a published day is a snapshot of available facts."""
    async with db.connect() as conn:
        row = (
            await conn.execute(
                text("""
                SELECT as_of, counts FROM analytics.auth_daily
                WHERE space_id=:space AND service=:service AND day=:day AND zone=:zone
            """),
                {"space": scope.space_id, "service": scope.service, "day": day, "zone": zone},
            )
        ).one_or_none()
    return None if row is None else AuthDay(day, zone, row.as_of, row.counts)
