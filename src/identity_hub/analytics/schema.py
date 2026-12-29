"""Schema owned by the optional process. Never part of the Core migrations."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .model import SERIES

_DDL = (
    "CREATE SCHEMA IF NOT EXISTS analytics",
    "CREATE TABLE IF NOT EXISTS analytics.schema_version (version smallint PRIMARY KEY)",
    "CREATE SEQUENCE IF NOT EXISTS analytics.attempt",
    """CREATE TABLE IF NOT EXISTS analytics.auth_daily (
        space_id uuid NOT NULL, service varchar(64) NOT NULL, day date NOT NULL,
        zone text NOT NULL, attempt bigint NOT NULL, as_of timestamptz NOT NULL,
        counts jsonb NOT NULL, PRIMARY KEY (space_id, service, day)
    )""",
    """CREATE TABLE IF NOT EXISTS analytics.series (
        id smallint PRIMARY KEY, name text NOT NULL UNIQUE
    )""",
    """CREATE TABLE IF NOT EXISTS analytics.coverage (
        space_id uuid NOT NULL, service varchar(64) NOT NULL, hour_utc timestamptz NOT NULL,
        attempt bigint NOT NULL, as_of timestamptz NOT NULL,
        PRIMARY KEY (space_id, service, hour_utc)
    )""",
    "CREATE INDEX IF NOT EXISTS ih_coverage_expiry ON analytics.coverage (hour_utc)",
    """CREATE TABLE IF NOT EXISTS analytics.hourly (
        space_id uuid NOT NULL, service varchar(64) NOT NULL, hour_utc timestamptz NOT NULL,
        series_id smallint NOT NULL REFERENCES analytics.series (id),
        count bigint NOT NULL CHECK (count >= 0),
        PRIMARY KEY (space_id, service, hour_utc, series_id),
        FOREIGN KEY (space_id, service, hour_utc)
            REFERENCES analytics.coverage (space_id, service, hour_utc) ON DELETE CASCADE
    )""",
)


async def migrate(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(62480317)"))
        for ddl in _DDL:
            await conn.execute(text(ddl))
        versions: list[int] = list(
            (await conn.execute(text("SELECT version FROM analytics.schema_version"))).scalars()
        )
        if versions == [1]:
            await conn.execute(text("UPDATE analytics.schema_version SET version = 2"))
        elif not versions:
            await conn.execute(text("INSERT INTO analytics.schema_version VALUES (2)"))
        elif versions != [2]:
            raise RuntimeError("Unknown analytics schema version")
        await conn.execute(
            text("INSERT INTO analytics.series VALUES (:id, :name) ON CONFLICT (id) DO NOTHING"),
            [{"id": code, "name": name} for code, name in SERIES.items()],
        )
        if dict((await conn.execute(text("SELECT id, name FROM analytics.series"))).tuples().all()) != SERIES:
            raise RuntimeError("Hourly series registry differs from schema")
