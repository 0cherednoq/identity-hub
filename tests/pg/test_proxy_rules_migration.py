"""Подъём и откат ревизии данных прокси в отдельной схеме."""

from __future__ import annotations

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub.postgres.migrate import alembic_config, migrate

pytestmark = pytest.mark.pg


async def test_proxy_rules_migration(engine: AsyncEngine) -> None:
    schema = "ih_proxy_rules_migration"
    proxies = f"{schema}.ih_proxies"
    groups = f"{schema}.ih_proxy_groups"
    policies = f"{schema}.ih_service_proxy_policies"
    version = text(f"SELECT version_num FROM {schema}.ih_alembic_version")

    await migrate(engine, db_schema=schema, revision="0052")
    async with engine.begin() as conn:
        space = (
            await conn.execute(
                text(
                    f"INSERT INTO {schema}.ih_spaces (id, slug, title) "
                    "VALUES (gen_random_uuid(), 'migration', 'Migration') RETURNING id"
                )
            )
        ).scalar_one()
        await conn.execute(
            text(f"INSERT INTO {groups} (space_id, name) VALUES (:space, 'gate')"), {"space": space}
        )
        await conn.execute(
            text(
                f"INSERT INTO {proxies} (id, space_id, pool, scheme, host, port, fingerprint, status, "
                "error_score, fail_streak, status_changed_at, status_source, "
                "max_identities, payload, enabled) "
                "SELECT gen_random_uuid(), :space, 'gate', 'http', 'test.local', 80, status, status, "
                "0, 0, '2026-01-01 UTC', 'command', 5, '{}', status <> 'alive' "
                "FROM unnest(ARRAY['alive', 'quarantined', 'dead']) AS status"
            ),
            {"space": space},
        )

    await migrate(engine, db_schema=schema, revision="0053")
    async with engine.begin() as conn:
        assert await conn.scalar(version) == "0053"
        rows = (
            await conn.execute(
                text(
                    f"SELECT status, down_since, status_changed_at, max_identities, kind, country, "
                    f"country_source, resting_until FROM {proxies}"
                )
            )
        ).all()
        assert len(rows) == 3
        for status, since, changed, limit, kind, country, source, resting in rows:
            assert since == (None if status == "alive" else changed)
            assert (limit, kind, country, source, resting) == (5, None, None, None, None)
        group = (
            await conn.execute(
                text(
                    f"SELECT title, access, provider_url, default_kind, created_at = updated_at FROM {groups}"
                )
            )
        ).one()
        assert group == ("gate", None, None, None, True)
        assert await conn.scalar(text(f"SELECT count(*) FROM {policies}")) == 0
        indexes = (
            await conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE schemaname = :schema"), {"schema": schema}
            )
        ).scalars()
        assert {f"ix_ih_proxies_space_{field}" for field in ("country", "kind", "status")} <= set(indexes)
        await conn.execute(text(f"UPDATE {proxies} SET max_identities = NULL WHERE status = 'alive'"))

    with pytest.raises(IntegrityError, match="max_identities"):
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0052"))
    async with engine.begin() as conn:
        assert await conn.scalar(version) == "0053"
        assert await conn.scalar(text(f"SELECT count(*) FROM {proxies} WHERE max_identities IS NULL")) == 1
        await conn.execute(text(f"UPDATE {proxies} SET max_identities = 7 WHERE max_identities IS NULL"))
        await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0052"))
        assert await conn.scalar(version) == "0052"
        assert await conn.scalar(text(f"SELECT to_regclass('{policies}')")) is None
        columns = (
            await conn.execute(
                text(
                    "SELECT column_name, is_nullable FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = 'ih_proxies'"
                ),
                {"schema": schema},
            )
        ).all()
        assert dict(columns)["max_identities"] == "NO"
        assert not {"kind", "country", "country_source", "down_since", "resting_until"} & dict(columns).keys()
        assert await conn.scalar(text(f"SELECT max_identities FROM {proxies} WHERE status = 'alive'")) == 7
