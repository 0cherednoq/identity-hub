"""Подъём и откат ревизии 0054."""

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub.postgres.migrate import alembic_config, migrate

pytestmark = pytest.mark.pg


async def test_field_changes_migration(engine: AsyncEngine) -> None:
    schema = "ih_field_changes_migration"
    table = f"{schema}.ih_field_changes"
    version = text(f"SELECT version_num FROM {schema}.ih_alembic_version")
    await migrate(engine, db_schema=schema, revision="0053")
    async with engine.begin() as conn:
        assert await conn.scalar(text(f"SELECT to_regclass('{table}')")) is None
    await migrate(engine, db_schema=schema, revision="0054")
    async with engine.begin() as conn:
        assert await conn.scalar(version) == "0054"
        assert await conn.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        indexes = dict(
            (
                await conn.execute(
                    text(
                        "SELECT indexname, indexdef FROM pg_indexes "
                        "WHERE schemaname = :schema AND tablename = 'ih_field_changes'"
                    ),
                    {"schema": schema},
                )
            ).all()
        )
        assert (
            "(identity_id, field, changed_at DESC, id DESC)" in indexes["ix_ih_field_changes_identity_field"]
        )
        assert "(space_id, service, field, changed_at)" in indexes["ix_ih_field_changes_space_service_field"]
        insert = text(
            f"INSERT INTO {table} (space_id, service, identity_id, field, kind, actor, new_num, new_text) "
            "VALUES (gen_random_uuid(), 'farm', gen_random_uuid(), 'data.wallet.coins', "
            ":kind, 'test', 1, :label)"
        )
        await conn.execute(insert, {"kind": "initial", "label": None})
        for params in ({"kind": "unknown", "label": None}, {"kind": "initial", "label": "text"}):
            with pytest.raises(IntegrityError):
                async with conn.begin_nested():
                    await conn.execute(insert, params)
        await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0053"))
        assert await conn.scalar(version) == "0053"
        assert await conn.scalar(text(f"SELECT to_regclass('{table}')")) is None
