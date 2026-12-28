"""Ограничение фоновых прогонов при обновлении и откате ревизии 0052."""

from __future__ import annotations

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub.postgres.migrate import alembic_config, migrate

pytestmark = pytest.mark.pg


async def test_0052_accepts_merge_and_guards_downgrade(engine: AsyncEngine) -> None:
    schema = "ih_import_merge_migration"
    insert_run = text(
        f'INSERT INTO "{schema}".ih_import_runs (id, space_id, service, actor, source, on_existing) '
        f"SELECT gen_random_uuid(), id, 'fake_tg', 'test', 'test.csv', :mode FROM \"{schema}\".ih_spaces"
    )
    version = text(f'SELECT version_num FROM "{schema}".ih_alembic_version')
    await migrate(engine, db_schema=schema, revision="0051")
    async with engine.begin() as conn:
        await conn.execute(
            text(f"""INSERT INTO "{schema}".ih_services (name, title) VALUES ('fake_tg', 'Fake TG')""")
        )
        await conn.execute(
            text(
                f'INSERT INTO "{schema}".ih_spaces (id, slug, title) '
                "VALUES (gen_random_uuid(), 'migration', 'Migration')"
            )
        )
        await conn.execute(insert_run, {"mode": "update"})
    with pytest.raises(IntegrityError, match="ck_ih_import_runs_on_existing_valid"):
        async with engine.begin() as conn:
            await conn.execute(insert_run, {"mode": "merge"})

    await migrate(engine, db_schema=schema, revision="0052")
    async with engine.begin() as conn:
        assert await conn.scalar(version) == "0052"
        await conn.execute(insert_run, {"mode": "merge"})
    with pytest.raises(RuntimeError, match="существуют прогоны импорта в режиме merge"):
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0051"))
    async with engine.begin() as conn:
        assert await conn.scalar(version) == "0052"
        await conn.execute(text(f"DELETE FROM \"{schema}\".ih_import_runs WHERE on_existing = 'merge'"))
        await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0051"))
        assert await conn.scalar(version) == "0051"
        assert await conn.scalar(text(f'SELECT on_existing FROM "{schema}".ih_import_runs')) == "update"
    with pytest.raises(IntegrityError, match="ck_ih_import_runs_on_existing_valid"):
        async with engine.begin() as conn:
            await conn.execute(insert_run, {"mode": "merge"})
