"""Read and publish bounded hourly snapshots on the independent reporting database."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from .model import HOUR, SERIES, Report, Scope, Window, floor_hour, hours, report


class BudgetExceeded(RuntimeError):
    pass


def engine(url: str) -> AsyncEngine:
    return create_async_engine(
        url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=3,
        hide_parameters=True,
        connect_args={"timeout": 5, "command_timeout": 15},
    )


_CLOCK = "date_trunc('hour', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
_START = f"({_CLOCK}) - make_interval(hours => :hours)"
_READ = text(f"""
    SELECT c.hour_utc, c.as_of, h.series_id, h.count
    FROM analytics.coverage c LEFT JOIN analytics.hourly h
      USING (space_id, service, hour_utc)
    WHERE c.space_id = :space AND c.service = :service
      AND c.hour_utc >= {_START} AND c.hour_utc < {_CLOCK}
    ORDER BY c.hour_utc, h.series_id
""")
_CLAIM = text(f"""
    INSERT INTO analytics.coverage (space_id, service, hour_utc, attempt, as_of)
    SELECT :space, :service, :hour, :attempt, :as_of
    WHERE CAST(:hour AS timestamptz) >= {_START} AND CAST(:hour AS timestamptz) < {_CLOCK}
    ON CONFLICT (space_id, service, hour_utc) DO UPDATE
    SET attempt = excluded.attempt, as_of = excluded.as_of
    WHERE analytics.coverage.attempt < excluded.attempt
      AND analytics.coverage.as_of <= excluded.as_of
    RETURNING attempt
""")
_USAGE = text("""
    WITH scopes AS (
        SELECT space_id, service FROM analytics.coverage
        UNION SELECT space_id, service FROM analytics.auth_daily
    )
    SELECT pg_total_relation_size('analytics.hourly')
         + pg_total_relation_size('analytics.auth_daily')
         + pg_total_relation_size('analytics.coverage')
         + pg_total_relation_size('analytics.series') AS bytes,
        (SELECT count(*) FROM scopes) AS pairs,
        EXISTS (SELECT FROM scopes WHERE space_id=:space AND service=:service) AS known
""")


async def _lock(conn: AsyncConnection) -> None:
    await conn.execute(text("SET LOCAL lock_timeout = '2s'"))
    await conn.execute(text("SELECT pg_advisory_xact_lock(62480317)"))


async def _check_budget(conn: AsyncConnection, scope: Scope, max_pairs: int, max_bytes: int) -> None:
    usage = (await conn.execute(_USAGE, {"space": scope.space_id, "service": scope.service})).one()
    if usage.bytes >= max_bytes or (not usage.known and usage.pairs >= max_pairs):
        raise BudgetExceeded("Reporting storage limit reached")


class ReportUnavailable(RuntimeError):
    """The caller can fail this report without affecting command handling."""


async def read_report(db: AsyncEngine, scope: Scope, window: Window = "24h") -> Report:
    hours(window)
    try:
        return await _read_report(db, scope, window)
    except Exception as exc:
        raise ReportUnavailable("Hourly reports unavailable") from exc


async def _read_report(db: AsyncEngine, scope: Scope, window: Window = "24h") -> Report:
    params = {"space": scope.space_id, "service": scope.service, "hours": hours(window)}
    async with db.begin() as conn:
        await conn.execute(text("SET TRANSACTION READ ONLY"))
        now: datetime = (await conn.execute(text("SELECT now()"))).scalar_one()
        rows = await conn.execute(_READ, params)
        return report(window, now, [(r.hour_utc, r.as_of, r.series_id, r._mapping["count"]) for r in rows])


async def purge(db: AsyncEngine, window: Window) -> None:
    async with db.begin() as conn:
        await _lock(conn)
        await conn.execute(
            text(f"DELETE FROM analytics.coverage WHERE hour_utc < {_START}"),
            {"hours": hours(window)},
        )
        await conn.execute(
            text(
                "DELETE FROM analytics.auth_daily "
                "WHERE day < (now() AT TIME ZONE zone)::date - CAST(:days AS int)"
            ),
            {"days": hours(window) // 24},
        )


async def publish(
    db: AsyncEngine,
    scope: Scope,
    window: Window,
    hour: datetime,
    attempt: int,
    as_of: datetime,
    counts: dict[int, int],
    *,
    max_pairs: int,
    max_bytes: int,
) -> bool:
    if hour != floor_hour(hour) or as_of < hour + HOUR:
        raise ValueError("Expected a closed UTC hour")
    if counts.keys() - SERIES.keys() or any(count < 0 for count in counts.values()):
        raise ValueError("Unknown series or negative count")
    key = {"space": scope.space_id, "service": scope.service, "hour": hour}
    async with db.begin() as conn:
        await _lock(conn)
        await _check_budget(conn, scope, max_pairs, max_bytes)
        params = {**key, "hours": hours(window), "attempt": attempt, "as_of": as_of}
        if (await conn.execute(_CLAIM, params)).scalar_one_or_none() is None:
            return False
        await conn.execute(
            text(
                "DELETE FROM analytics.hourly WHERE space_id=:space AND service=:service AND hour_utc=:hour"
            ),
            key,
        )
        if counts:
            await conn.execute(
                text("""INSERT INTO analytics.hourly (space_id, service, hour_utc, series_id, count)
                        VALUES (:space, :service, :hour, :code, :value)"""),
                [{**key, "code": k, "value": v} for k, v in counts.items()],
            )
        return True
