"""S5.1: dual-format credentials/session storage on every backend (D-313)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.fixtures.services import FAKE_EXCHANGE, FAKE_TG

from identity_hub import (
    IdentityCreate,
    IdentityHub,
    ImportRecord,
    SecretRef,
    ValidationFailed,
)
from identity_hub.clock import FakeClock
from identity_hub.testing import MemoryStore

pytestmark = pytest.mark.conformance


@pytest.fixture
async def plaintext_hub(
    backend_sessionmaker: async_sessionmaker[AsyncSession] | None,
) -> AsyncIterator[IdentityHub]:
    if backend_sessionmaker is None:
        clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
        hub = IdentityHub(
            services=[FAKE_TG, FAKE_EXCHANGE],
            store=MemoryStore(clock),
            clock=clock,
        )
    else:
        hub = IdentityHub(
            backend_sessionmaker,
            services=[FAKE_TG, FAKE_EXCHANGE],
        )
    await hub.start()
    yield hub
    await hub.aclose()


def test_unknown_secret_storage_is_rejected() -> None:
    with pytest.raises(ValidationFailed, match="secret_storage"):
        IdentityHub(
            store=MemoryStore(),
            secret_storage="cleartext",
        )


async def test_plaintext_is_the_default_storage_mode() -> None:
    hub = IdentityHub(
        services=[FAKE_TG],
        store=MemoryStore(),
    )
    await hub.start()
    space = hub.space(f"plain-default-{uuid4().hex[:8]}", create=True)
    await space.identities.create(
        IdentityCreate(
            service="fake_tg",
            external_ref="+plain-default",
            credentials={"phone": "+plain-default", "password": "visible"},
        ),
        actor="test",
    )
    identity = await space.identities.get_by_ref("fake_tg", "+plain-default")
    assert (await space.secrets.reveal(identity.id, SecretRef.CREDENTIALS))["password"] == "visible"
    await hub.aclose()


async def test_plaintext_public_flows(plaintext_hub: IdentityHub) -> None:
    slug = f"plain-{uuid4().hex[:8]}"
    space = plaintext_hub.space(slug, create=True)
    plain = await space.identities.create(
        IdentityCreate(
            service="fake_tg",
            external_ref="+plain",
            lifecycle="ready",
            credentials={"phone": "+plain", "password": "plain-pass"},
            session={"auth_key": "plain-session"},
        ),
        actor="test",
    )

    async with space.pools.define("plain", service="fake_tg", holder="worker").lease() as lease:
        credentials = await lease.credentials()
        session = await lease.session()
        assert credentials is not None and credentials.password.get_secret_value() == "plain-pass"
        assert session is not None and session.auth_key.get_secret_value() == "plain-session"

    revealed = await space.secrets.reveal(plain.id, SecretRef.CREDENTIALS, actor="admin", reason="проверка")
    assert revealed["password"] == "plain-pass"

    report = await space.imports.run(
        service="fake_tg",
        records=[
            ImportRecord(
                external_ref="+imported",
                credentials={"phone": "+imported", "password": "import-pass"},
                sessions={"default": {"auth_key": "import-session"}},
            )
        ],
        actor="test",
    )
    assert len(report.created) == 1 and not report.failed
    imported = await space.identities.get_by_ref("fake_tg", "+imported")
    assert (
        await space.secrets.reveal(imported.id, SecretRef.session(), actor="admin", reason="проверка импорта")
    )["auth_key"] == "import-session"


async def test_plaintext_secret_size_limit(plaintext_hub: IdentityHub) -> None:
    space = plaintext_hub.space(f"plain-limit-{uuid4().hex[:8]}", create=True)
    with pytest.raises(ValidationFailed, match="512 KiB"):
        await space.identities.create(
            IdentityCreate(
                service="fake_tg",
                external_ref="+too-large",
                credentials={"phone": "+too-large", "password": "x" * (512 * 1024)},
            ),
            actor="test",
        )
