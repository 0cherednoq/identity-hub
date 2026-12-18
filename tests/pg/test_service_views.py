"""BN6.1: ревизия 0056 вверх и вниз, один общий вид на сервис и гонка первой записи."""

import asyncio
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from identity_hub import ConcurrentModification, IdentityHub, Service
from identity_hub.postgres.migrate import alembic_config, migrate
from tests.fixtures.services import FAKE_TG

pytestmark = pytest.mark.pg


async def test_service_views_migration(engine: AsyncEngine) -> None:
    schema = "ih_service_views_migration"
    exists = text(f"SELECT to_regclass('{schema}.ih_service_views')")
    await migrate(engine, db_schema=schema, revision="0055")
    async with engine.begin() as conn:
        assert await conn.scalar(exists) is None
    await migrate(engine, db_schema=schema, revision="0056")
    insert = text(
        f"INSERT INTO {schema}.ih_service_views (id, service, owner, config, revision, updated_by) "
        "VALUES (gen_random_uuid(), 'svc', :owner, '{}', 1, 'test')"
    )
    async with engine.begin() as conn:
        assert await conn.scalar(text(f"SELECT version_num FROM {schema}.ih_alembic_version")) == "0056"
        await conn.execute(text(f"INSERT INTO {schema}.ih_services (name, title) VALUES ('svc', 'Svc')"))
        for owner in (None, "anna", "boris"):
            await conn.execute(insert, {"owner": owner})
    for owner in (None, "anna"):
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(insert, {"owner": owner})
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"INSERT INTO {schema}.ih_service_views (id, service, config, revision, updated_by) "
                    "VALUES (gen_random_uuid(), 'svc', '[]', 1, 'test')"
                )
            )
    async with engine.begin() as conn:
        await conn.execute(text(f"DELETE FROM {schema}.ih_services WHERE name = 'svc'"))
        assert await conn.scalar(text(f"SELECT count(*) FROM {schema}.ih_service_views")) == 0
        await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0055"))
        assert await conn.scalar(exists) is None


async def test_first_save_race_keeps_one_view(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    service = Service(name=f"views_{uuid4().hex[:12]}", title="Виды", profile=FAKE_TG.profile)
    async with IdentityHub(sessionmaker, services=[service]) as hub:
        results = await asyncio.gather(
            *(
                hub.views.save(service.name, {"sort": {"field": "standing"}}, revision=0, actor=f"a{index}")
                for index in range(4)
            ),
            return_exceptions=True,
        )
        saved = [result for result in results if not isinstance(result, BaseException)]
        assert len(saved) == 1 and saved[0].revision == 1
        assert all(isinstance(result, ConcurrentModification) for result in results if result not in saved)
        assert (await hub.views.get(service.name)).updated_by == saved[0].updated_by
