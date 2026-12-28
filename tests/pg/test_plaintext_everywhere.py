"""S13.1 (D-323): режим plaintext хранит ОТКРЫТО все виды секретов, не только creds/sessions."""

from __future__ import annotations

from dataclasses import replace

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_hub import SecretRef
from identity_hub.hub import IdentityHub
from tests.fixtures.api import add_proxy, register
from tests.fixtures.services import FAKE_TG, TgCredentials

pytestmark = pytest.mark.pg


async def _plaintext_hub(sessionmaker: async_sessionmaker[AsyncSession]) -> IdentityHub:
    secret_service = replace(FAKE_TG, name="plain_tg")
    hub = IdentityHub(
        sessionmaker,
        services=[secret_service],
    )
    await hub.start()
    return hub


async def _scalar(sessionmaker: async_sessionmaker[AsyncSession], sql: str) -> object:
    async with sessionmaker() as session:
        return (await session.execute(text(sql))).scalar_one()


async def test_all_secret_stores_readable_in_plaintext_mode(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    hub = await _plaintext_hub(sessionmaker)
    space = hub.space("plain", "Plain", create=True)
    registered = await register(
        space,
        service="plain_tg",
        external_ref="+plain",
        credentials=TgCredentials(phone="+plain", password=SecretStr("creds-pw")),
        session={"auth_key": "auth-secret", "dc_id": 2},
        profile={"first_name": "Ada", "country": "GB"},  # first_name — секретная часть профиля
    )
    identity_id = registered.identity_id
    await add_proxy(space, "http://login:proxypw@127.0.0.1:8080", pool="plain")
    await space.webhooks.create(
        url="https://hooks.example.test/x", secret=SecretStr("wh-secret"), event_types=["*"]
    )
    await space.notifications.create_telegram_channel(
        "chan", bot_token=SecretStr("123456:bot-secret"), chat_id=1
    )

    # 1. Сырые колонки: payload заполнен, шифр пуст — читается без мастер-ключа.
    checks = {
        "ih_credentials": "payload IS NOT NULL",
        "ih_sessions": "payload IS NOT NULL",
        "ih_proxies": "payload IS NOT NULL",
        "ih_webhook_endpoints": "payload IS NOT NULL",
        "ih_notification_channels": "payload IS NOT NULL",
    }
    for table, cond in checks.items():
        total = await _scalar(sessionmaker, f"SELECT count(*) FROM {table}")
        matching = await _scalar(sessionmaker, f"SELECT count(*) FROM {table} WHERE {cond}")
        assert total and total == matching, f"{table}: {matching}/{total} в plaintext"

    profile_open = await _scalar(
        sessionmaker,
        f"SELECT profile->>'first_name' = 'Ada' FROM ih_identities WHERE id = '{identity_id}'",
    )
    assert profile_open is True

    # 2. Открытый пароль прокси виден прямым SQL.
    proxy_pw = await _scalar(
        sessionmaker, "SELECT payload->>'password' FROM ih_proxies WHERE host = '127.0.0.1'"
    )
    assert proxy_pw == "proxypw"

    # 3. Публичное чтение по-прежнему работает (смешиваемость формата).
    revealed = await space.secrets.reveal(identity_id, SecretRef.CREDENTIALS, actor="admin", reason="тест")
    assert revealed["password"] == "creds-pw"
    assert (await space.identities.get(identity_id)).profile["first_name"] == "Ada"
    await hub.aclose()
