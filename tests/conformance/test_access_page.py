"""Чтение страницы доступов на обоих хранилищах."""

from uuid import uuid4

import pytest
from pydantic import BaseModel

from identity_hub import (
    BrowserSession,
    IdentityCreate,
    IdentityHub,
    NotFound,
    RuntimeServiceCreate,
    RuntimeServiceDefinition,
    Service,
)
from identity_hub.testing import MemoryStore

pytestmark = pytest.mark.conformance


class AccessCredentials(BaseModel):
    login: str
    password: str


class AccessConfig(BaseModel):
    pass


class AccessTemplate:
    name = "access/v1"
    config_schema = AccessConfig

    def build(self, definition: RuntimeServiceDefinition) -> Service[AccessCredentials, BrowserSession]:
        return Service(
            name=definition.name,
            title=definition.title,
            credentials=AccessCredentials,
            session=BrowserSession,
            login_field="login",
            password_field="password",
        )


async def test_access_page_reads_runtime_definitions_once_per_service(backend_sessionmaker, monkeypatch):
    store = MemoryStore() if backend_sessionmaker is None else None
    async with (
        IdentityHub(backend_sessionmaker, store=store, service_templates=[AccessTemplate()]) as writer,
        IdentityHub(backend_sessionmaker, store=store, service_templates=[AccessTemplate()]) as reader,
    ):
        slug = f"access-{uuid4().hex[:8]}"
        space = await writer.spaces.ensure(slug)
        read_space = reader.space(slug)
        names = [f"access_{uuid4().hex[:8]}" for _ in range(2)]
        definitions = [
            (
                await writer.service_definitions.ensure(
                    RuntimeServiceCreate(name=name, title=name, url=None, template=AccessTemplate.name),
                    actor="test",
                    idempotency_key=name,
                )
            )[0]
            for name in names
        ]
        ids = [
            (
                await space.identities.create(
                    IdentityCreate(
                        service=name,
                        external_ref=f"user-{n}",
                        credentials={
                            "login": f"user-{n}",
                            "password": f"password-{n}",
                        },
                        session=BrowserSession(),
                    ),
                    actor="test",
                )
            ).id
            for n, name in enumerate([names[0], names[0], names[1]])
        ]
        for name in names:
            with pytest.raises(NotFound):
                reader.service(name)

        lookups = []
        get_definition = reader._store.get_service_definition
        removed = set()

        async def record_lookup(name):
            lookups.append(name)
            return None if name in removed else await get_definition(name)

        monkeypatch.setattr(reader._store, "get_service_definition", record_lookup)
        for disable in (False, True):
            if disable:
                await writer.service_definitions.disable(
                    names[0], expected_revision=definitions[0].revision, actor="test"
                )
            lookups.clear()
            page = await read_space.secrets.access_page(ids)
            assert sorted(lookups) == sorted(names)
            for n, identity_id in enumerate(ids):
                summary = page[identity_id]
                assert (summary.login, summary.password) == (f"user-{n}", f"password-{n}")
                assert [session.cookie_count for session in summary.sessions] == [0]

        removed.add(names[1])
        lookups.clear()
        page = await read_space.secrets.access_page(ids)
        assert sorted(lookups) == sorted(names)
        assert (page[ids[-1]].login, page[ids[-1]].password) == (None, None)
        assert [session.cookie_count for session in page[ids[-1]].sessions] == [None]
