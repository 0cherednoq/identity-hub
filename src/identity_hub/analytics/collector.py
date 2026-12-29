"""Read committed, bounded groups with a connection owned exclusively by the collector."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .daily import DAY, collect_auth_day
from .model import HOUR, SERIES, Scope, Window, first_full_hour, floor_hour, hours
from .storage import publish, purge

_log = logging.getLogger(__name__)


def _query(schema: str) -> str:
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}", schema):
        raise ValueError("Invalid source schema")
    # Keep each range indexable. The identity join can lose deleted accounts, so
    # even a successfully scanned hour is a snapshot, never certified complete.
    return f"""
        SELECT type AS code, count(*) AS n
        FROM "{schema}".ih_events
        WHERE space_id = :space AND service = :service
          AND occurred_at >= :start AND occurred_at < :end
        GROUP BY type
        UNION ALL
        SELECT 1001, count(*) FROM "{schema}".ih_lease_history h
        JOIN "{schema}".ih_identities i ON i.id = h.identity_id AND i.space_id = h.space_id
        WHERE h.space_id = :space AND i.service = :service
          AND h.acquired_at >= :start AND h.acquired_at < :end
        UNION ALL
        SELECT 1002, count(*) FROM "{schema}".ih_lease_history h
        JOIN "{schema}".ih_identities i ON i.id = h.identity_id AND i.space_id = h.space_id
        WHERE h.space_id = :space AND i.service = :service
          AND h.released_at >= :start AND h.released_at < :end
        UNION ALL
        SELECT CASE p.state WHEN 'succeeded' THEN 1003 WHEN 'failed' THEN 1004
                            WHEN 'cancelled' THEN 1005 END, count(*)
        FROM "{schema}".ih_provider_operations p
        JOIN "{schema}".ih_identities i ON i.id = p.identity_id AND i.space_id = p.space_id
        WHERE p.space_id = :space AND i.service = :service
          AND p.finished_at >= :start AND p.finished_at < :end
          AND p.state IN ('succeeded', 'failed', 'cancelled')
        GROUP BY p.state
    """


class Collector:
    def __init__(
        self,
        source: AsyncEngine,
        target: AsyncEngine,
        *,
        schema: str,
        scopes: tuple[Scope, ...],
        window: Window = "24h",
        auth_day_zone: str | None = None,
        max_pairs: int = 100,
        max_bytes: int = 256 * 1024 * 1024,
    ) -> None:
        if source is target:
            raise ValueError("Use independent connection pools")
        if not scopes or len(set(scopes)) != len(scopes) or len(scopes) > max_pairs or max_bytes <= 0:
            raise ValueError("Invalid scopes or resource limits")
        self.source = source
        self.target = target
        self.statement = text(_query(schema))
        self.schema = schema
        self.auth_zone = ZoneInfo(auth_day_zone) if auth_day_zone is not None else None
        self.scopes = scopes
        self.window = window
        self.duration = hours(window) * HOUR
        self.max_pairs = max_pairs
        self.max_bytes = max_bytes

    async def collect(self, scope: Scope, hour: datetime) -> bool:
        if scope not in self.scopes or hour != floor_hour(hour):
            raise ValueError("Unknown scope or unaligned hour")
        async with self.target.connect() as conn:
            attempt: int = (await conn.execute(text("SELECT nextval('analytics.attempt')"))).scalar_one()
        async with self.source.begin() as conn:
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            await conn.execute(text("SET LOCAL statement_timeout = '10s'"))
            as_of: datetime = (await conn.execute(text("SELECT now()"))).scalar_one()
            end = floor_hour(as_of)
            if not end - self.duration <= hour < end:
                raise ValueError("Hour outside the collection window")
            params = {"space": scope.space_id, "service": scope.service, "start": hour, "end": hour + HOUR}
            result = await conn.execute(self.statement, params)
            counts = {row.code: row.n for row in result if row.code in SERIES and row.n > 0}
        # Release the source snapshot before waiting on the reporting database.
        return await publish(
            self.target,
            scope,
            self.window,
            hour,
            attempt,
            as_of,
            counts,
            max_pairs=self.max_pairs,
            max_bytes=self.max_bytes,
        )

    async def collect_day(self, scope: Scope, day: date) -> bool:
        if scope not in self.scopes or self.auth_zone is None:
            raise ValueError("Unknown scope or daily auth reporting disabled")
        return await collect_auth_day(
            self.source,
            self.target,
            self.schema,
            scope,
            day,
            self.auth_zone,
            self.window,
            max_pairs=self.max_pairs,
            max_bytes=self.max_bytes,
        )

    async def collect_yesterday(self) -> date:
        """Run once for the last closed local day, without publishing hourly data."""
        if self.auth_zone is None:
            raise ValueError("A timezone is required for daily auth reporting")
        # Choose one day for the whole job using the source clock, including
        # when a scheduler runs in a different timezone or near midnight.
        async with self.source.connect() as conn:
            as_of: datetime = (await conn.execute(text("SELECT now()"))).scalar_one()
        day = as_of.astimezone(self.auth_zone).date() - DAY
        await purge(self.target, self.window)
        for scope in self.scopes:
            if not await self.collect_day(scope, day):
                raise RuntimeError("Daily auth snapshot superseded or outside the target window")
        return day

    async def run(self) -> None:
        # A new process starts a new collection period. Never fill downtime with zeros.
        start = first_full_hour(datetime.now(UTC))
        last_end = start
        local_day = datetime.now(self.auth_zone).date() if self.auth_zone is not None else None
        pending: dict[Scope, int] = {}
        retry: dict[tuple[Scope, datetime], int] = {}
        while True:
            try:
                await purge(self.target, self.window)
            except Exception as exc:
                _log.warning("Hourly expiry unavailable (%s)", type(exc).__name__)
                await asyncio.sleep(60)
                continue
            end = floor_hour(datetime.now(UTC))
            if end > last_end:
                # At most one window is tracked. Replay two closed hours on the next tick.
                first = max(start, end - self.duration, last_end - 2 * HOUR)
                for scope in self.scopes:
                    hour = first
                    while hour < end:
                        retry.setdefault((scope, hour), 0)
                        hour += HOUR
                last_end = end
            # Bound the work of a recovery pass even after a long database outage.
            failures = 0
            for key in list(retry)[: self.max_pairs * 3]:
                scope, hour = key
                if hour < end - self.duration:
                    del retry[key]
                    continue
                try:
                    await self.collect(scope, hour)
                except Exception as exc:
                    failures += 1
                    retry[key] += 1
                    _log.warning("Hourly publication failed for %s (%s)", hour, type(exc).__name__)
                    if retry[key] >= 3:
                        del retry[key]
                    else:
                        # Rotate failing pairs so an unhealthy scope cannot starve others.
                        retry[key] = retry.pop(key)
                    if failures >= 3:
                        break
                    continue
                del retry[key]
            if self.auth_zone is not None:
                today = datetime.now(self.auth_zone).date()
                if local_day != today:
                    local_day = today
                    pending = dict.fromkeys(self.scopes, 0)
                # Do not wait on every scope during a source outage. Keep the
                # hourly loop responsive and retry at most three times per day.
                for scope in list(pending):
                    if failures >= 3:
                        break
                    try:
                        if not await self.collect_day(scope, today - DAY):
                            _log.info("Daily auth snapshot superseded or outside the target window")
                    except Exception as exc:
                        attempts = pending.pop(scope) + 1
                        _log.warning("Daily auth publication failed (%s)", type(exc).__name__)
                        if attempts < 3:
                            pending[scope] = attempts
                        failures += 1
                    else:
                        del pending[scope]
            await asyncio.sleep(300)
