"""BN5.5: ревизия 0055 вверх и вниз, параллельные пересчёты часов и срезы на PostgreSQL."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from identity_hub import IdentityCreate, IdentityHub
from identity_hub.postgres.migrate import alembic_config, migrate
from identity_hub.postgres.models import FieldHourCoverageRecord, FieldSampleCoverageRecord
from tests.fixtures.field_history import COINS, LEDGER, register_ledger

pytestmark = pytest.mark.pg

HOUR = timedelta(hours=1)
TABLES = ("ih_field_hour_coverage", "ih_field_hours", "ih_field_sample_coverage", "ih_field_samples")


async def test_field_hours_migration(engine: AsyncEngine) -> None:
    schema = "ih_field_hours_migration"
    version = text(f"SELECT version_num FROM {schema}.ih_alembic_version")
    exists = [text(f"SELECT to_regclass('{schema}.{table}')") for table in TABLES]
    await migrate(engine, db_schema=schema, revision="0054")
    async with engine.begin() as conn:
        assert [await conn.scalar(query) for query in exists] == [None] * 4
    await migrate(engine, db_schema=schema, revision="0055")
    async with engine.begin() as conn:
        assert await conn.scalar(version) == "0055"
        indexes = dict(
            (
                await conn.execute(
                    text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :schema"),
                    {"schema": schema},
                )
            ).all()
        )
        assert "(space_id, hour)" in indexes["ix_ih_field_hours_space_hour"]
        assert "(space_id, service, taken_at)" in indexes["ix_ih_field_samples_coverage"]
        assert "(space_id, service, field, standing, taken_at)" in indexes["pk_ih_field_samples"]
        space_id = await conn.scalar(
            text(
                f"INSERT INTO {schema}.ih_spaces (id, slug, title) "
                "VALUES (gen_random_uuid(), 'm', 'M') RETURNING id"
            )
        )
        hour = datetime(2026, 1, 1, 10, tzinfo=UTC)
        params = {"space": space_id, "hour": hour}
        await conn.execute(
            text(f"INSERT INTO {schema}.ih_field_hour_coverage (space_id, hour) VALUES (:space, :hour)"),
            params,
        )
        insert_hour = text(
            f"INSERT INTO {schema}.ih_field_hours "
            "(space_id, service, field, hour, increase, decrease, changes) "
            "VALUES (:space, 'farm', 'data.wallet.coins', :hour, 1.5, 0, :changes)"
        )
        await conn.execute(insert_hour, {**params, "changes": 1})
        for bad in ({**params, "changes": 0}, {**params, "hour": hour + HOUR, "changes": 1}):
            with pytest.raises(IntegrityError):  # нет изменений или час не отмечен пересчитанным
                async with conn.begin_nested():
                    await conn.execute(insert_hour, bad)
        await conn.execute(
            text(
                f"INSERT INTO {schema}.ih_field_sample_coverage "
                "(space_id, service, taken_at, source, fields) "
                "VALUES (:space, 'farm', :hour, 'scheduled', ARRAY['data.wallet.coins'])"
            ),
            params,
        )
        await conn.execute(
            text(
                f"INSERT INTO {schema}.ih_field_samples "
                "(space_id, service, field, standing, taken_at, accounts, total, minimum, maximum) "
                "VALUES (:space, 'farm', 'data.wallet.coins', 'good', :hour, 2, 3, 1, 2)"
            ),
            params,
        )
        # удаление пространства убирает покрытие, а с ним итоги и строки срезов
        await conn.execute(text(f"DELETE FROM {schema}.ih_spaces WHERE id = :space"), params)
        counts = [await conn.scalar(text(f"SELECT count(*) FROM {schema}.{table}")) for table in TABLES]
        assert counts == [0, 0, 0, 0]
        await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0054"))
        assert await conn.scalar(version) == "0054"
        assert [await conn.scalar(query) for query in exists] == [None] * 4


async def test_parallel_rebuilds_and_captures_do_not_collide(
    hub: IdentityHub, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await register_ledger(hub)
    space = hub.space(f"hours-{uuid4().hex[:8]}", create=True)
    identity = await space.identities.create(IdentityCreate(service=LEDGER, external_ref="race"), actor="t")
    await space.data.patch(identity.id, "ledger.wallet", {"coins": 10}, actor="sync")
    await space.data.increment(identity.id, "ledger.wallet", {"coins": 5}, actor="worker")
    hour = (await hub._store.current_time()).astimezone(UTC).replace(minute=0, second=0, microsecond=0)

    rebuilt = await asyncio.gather(
        *(space.fields.rebuild_hours(start=hour - 3 * HOUR, end=hour + HOUR) for _ in range(4))
    )
    assert rebuilt == [rebuilt[0]] * 4
    points = await space.fields.series(LEDGER.name, COINS, start=hour - 3 * HOUR, end=hour + HOUR)
    assert sum(point.value or 0 for point in points) == Decimal(5)
    assert all(point.value is not None for point in points)

    await asyncio.gather(*(hub._field_totals.capture(space, hour, services=[LEDGER]) for _ in range(4)))
    balance = await space.fields.series(LEDGER.name, COINS, mode="balance", start=hour, end=hour + HOUR)
    assert (balance[0].value, balance[0].accounts) == (Decimal(15), 1)

    space_id = (await space.ref()).id
    async with sessionmaker() as session:
        hours = await session.scalar(
            select(func.count())
            .select_from(FieldHourCoverageRecord)
            .where(FieldHourCoverageRecord.space_id == space_id)
        )
        samples = await session.scalar(
            select(func.count())
            .select_from(FieldSampleCoverageRecord)
            .where(FieldSampleCoverageRecord.space_id == space_id)
        )
    assert (hours, samples) == (4, 1)
