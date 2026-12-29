"""Ревизия 0050 переносит открытые строки 0049 и отклоняет шифртекст."""

import ast
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from importlib import import_module
from inspect import getsource
from uuid import uuid4

import httpx
import pytest
import respx
from alembic import command
from pydantic import BaseModel, SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from identity_hub import (
    IdempotencyConflict,
    IdentityHub,
    ImportRecord,
    RuntimeServiceCreate,
    RuntimeServiceDefinition,
    SecretRef,
)
from identity_hub.dispatch.webhooks import verify_signature
from identity_hub.domain.fingerprint import fingerprint_value, sha256, value_fingerprint
from identity_hub.postgres.migrate import alembic_config, migrate
from tests.fixtures.services import FAKE_EXCHANGE

pytestmark = pytest.mark.pg
WEBHOOK = "https://migration.example.test/hook"


class Profile(BaseModel):
    country: str | None = None
    name: str | None = None


class Config(BaseModel):
    pass


class Template:
    name = "test-template"
    config_schema = Config

    def build(self, definition: RuntimeServiceDefinition):
        return replace(FAKE_EXCHANGE, name=definition.name, title=definition.title, profile=Profile)


class Telegram:
    def __init__(self):
        self.sent = []

    async def send_message(self, bot_token, chat_id, text, *, thread_id=None):
        self.sent.append((bot_token.get_secret_value(), chat_id, text))


@pytest.fixture
async def schema(engine: AsyncEngine) -> AsyncIterator[str]:
    name = f"ih_plain_{uuid4().hex[:10]}"
    await migrate(engine, db_schema=name, revision="0049")
    yield name
    async with engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))


async def _seed(engine: AsyncEngine, schema: str) -> dict:
    ids = {
        name: uuid4()
        for name in ("space", "identity", "proxy", "anonymous", "challenge", "webhook", "channel", "run")
    }
    async with engine.begin() as conn:
        await conn.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
        for statement in (
            """INSERT INTO ih_services
               (name, title, origin, template, config, idempotency_key, idempotency_fingerprint)
               VALUES ('svc', 'Service', 'runtime', 'test-template', '{}', 'boot', 'old-service-digest')""",
            """INSERT INTO ih_spaces (id, slug, title) VALUES (:space, 'main', 'Main')""",
            """INSERT INTO ih_identities
               (id, space_id, service, external_ref, normalized_ref, lifecycle, standing, auth_state,
                availability, error_score, fencing_seq, event_seq, profile, profile_payload)
               VALUES (:identity, :space, 'svc', 'account', 'account', 'ready', 'good', 'challenge',
                       'available', 0, 0, 0, '{"country":"GB"}', '{"name":"Ada"}')""",
            """INSERT INTO ih_credentials
               (id, identity_id, space_id, kind, name, version, payload, value_fingerprint)
               VALUES
               (gen_random_uuid(), :identity, :space, 'default', 'default', 1,
                '{"email":"ada@example.test","password":"same","totp_secret": null}', 'old-value'),
               (gen_random_uuid(), :identity, :space, 'default', 'alternate', 1,
                '{"email":"backup@example.test","password":"other","totp_secret": null}', 'old-alt')""",
            """INSERT INTO ih_sessions
               (id, identity_id, space_id, slot, status, written_by_fencing, version,
                payload, value_fingerprint)
               VALUES (gen_random_uuid(), :identity, :space, 'default', 'active', 0, 1,
                       '{"cookies":{"sid":"old"}}', 'old-session'),
                      (gen_random_uuid(), :identity, :space, 'backup', 'invalidated', 0, 1,
                       '{"cookies":{"sid":"backup"}}', 'old-backup')""",
            """INSERT INTO ih_proxies
               (id, space_id, pool, scheme, host, port, fingerprint, fingerprint_key_id, status,
                error_score, fail_streak, status_source, max_identities, payload)
               VALUES (:proxy, :space, 'main', 'http', 'proxy.test', 8080, 'keyed', 'k1', 'alive', 0, 0,
                       'command', 1, '{"username":"u","password":"p"}'),
                      (:anonymous, :space, 'main', 'http', 'proxy.test', 8080, 'unnamed', 'k1', 'alive', 0, 0,
                       'command', 1, '{"username": null,"password": null}')""",
            """INSERT INTO ih_verifications (identity_id, space_id, factor, attempts, evidence_payload)
               VALUES (:identity, :space, 'kyc_id', 1, '{"document_number":"AB123"}')""",
            """INSERT INTO ih_challenges
               (id, identity_id, space_id, kind, hint, context_payload, answer_payload, answered_at)
               VALUES (:challenge, :identity, :space, 'otp', 'OTP', '{"challenge":"abc"}', '12345', now())""",
            """INSERT INTO ih_webhook_endpoints
               (id, space_id, url, event_types, min_severity, enabled, failure_streak, payload)
               VALUES (:webhook, :space, 'https://migration.example.test/hook',
                       ARRAY['identity.updated'], 'info', true, 0, '{"current":"signing"}')""",
            """INSERT INTO ih_operation_keys
               (namespace, key, identity_id, space_id, operation, fingerprint_version, fingerprint,
                fingerprint_key_id, attempt, outcome, expires_at)
               VALUES (:namespace, 'old', :identity, CAST(:space AS uuid),
                       'replace_credentials', 1, 'old', 'k1', 1, 'succeeded', now() + interval '1 day')""",
            """INSERT INTO ih_import_runs (id, space_id, service, actor, source, total)
               VALUES (:run, :space, 'svc', 'test', 'legacy', 1)""",
            """INSERT INTO ih_import_items (run_id, position, space_id, payload)
               VALUES (:run, 0, :space,
                       '{"external_ref":"staged","credentials":{"email":"staged@site.test","password":"staged"}}')""",
            """INSERT INTO ih_notification_channels (id, space_id, title, kind, config, enabled, payload)
               VALUES (:channel, :space, 'ops', 'telegram', '{"chat_id": 42}', true,
                       '{"bot_token":"123:token"}')""",
        ):
            await conn.execute(text(statement), {**ids, "namespace": f"{ids['space']}:secrets"})
    return ids


@respx.mock
async def test_upgrade_reads_all_access_values(engine: AsyncEngine, schema: str) -> None:
    ids = await _seed(engine, schema)
    await migrate(engine, db_schema=schema)
    telegram = Telegram()
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(204))
    hub = IdentityHub(
        async_sessionmaker(engine, expire_on_commit=False),
        db_schema=schema,
        service_templates=[Template()],
        telegram_transport=telegram,
    )
    await hub.start()
    spec = RuntimeServiceCreate(name="svc", title="Service", url=None, template=Template.name)
    assert (await hub.service_definitions.ensure(spec, idempotency_key="boot", actor="test"))[0].name == "svc"
    async with engine.connect() as conn:
        digest = await conn.scalar(
            text(f"SELECT idempotency_fingerprint FROM \"{schema}\".ih_services WHERE name='svc'")
        )
        assert digest and digest != "old-service-digest"
    with pytest.raises(IdempotencyConflict):
        await hub.service_definitions.ensure(
            replace(spec, title="Different"), idempotency_key="boot", actor="test"
        )

    space = hub.space("main")
    identity_id = ids["identity"]
    assert (await space.identities.get(identity_id)).profile == {"country": "GB", "name": "Ada"}
    detail = await space.secrets.access(identity_id)
    assert {item.record.name: item.value["password"] for item in detail.credentials} == {
        "default": "same",
        "alternate": "other",
    }
    assert {item.slot: item.value["cookies"]["sid"] for item in detail.sessions} == {
        "default": "old",
        "backup": "backup",
    }
    assert await space.secrets.reveal(identity_id, SecretRef.evidence("kyc_id")) == {
        "document_number": "AB123"
    }
    for key, url in (("proxy", "http://u:p@proxy.test:8080"), ("anonymous", "http://proxy.test:8080")):
        assert await space.proxies.url(ids[key]) == url
        proxy, created = await space.proxies.ensure(url, group="main")
        assert proxy.id == ids[key] and not created

    report = await space.imports.run(
        service="svc",
        actor="test",
        on_existing="merge",
        records=[
            ImportRecord(
                external_ref="account", credentials={"email": "ada@example.test", "password": "same"}
            )
        ],
    )
    assert not report.failed
    assert len((await space.secrets.access(identity_id)).credentials) == 2
    await hub.dispatcher.drain()
    assert (await space.imports.get(ids["run"])).state == "succeeded"
    staged = await space.identities.get_by_ref("svc", "staged")
    assert (await space.secrets.reveal(staged.id, SecretRef.CREDENTIALS))["password"] == "staged"

    assert await space.webhooks.send_test(ids["webhook"]) == 204
    request = route.calls.last.request
    assert verify_signature(
        request.content, request.headers["X-Identity-Hub-Signature"], SecretStr("signing")
    )
    await space.notifications.send_test(ids["channel"], "проверка")
    assert telegram.sent == [("123:token", 42, "проверка")]

    # Ответ challenge нужен для продолжения входа и не выдаётся API чтения.
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(f"SELECT context_payload->>'challenge', answer_payload FROM \"{schema}\".ih_challenges")
            )
        ).one()
        assert tuple(row) == ("abc", "12345")
        assert await conn.scalar(text(f'SELECT count(*) FROM "{schema}".ih_operation_keys')) == 0
    await hub.aclose()


async def test_encrypted_row_leaves_0049_unchanged(engine: AsyncEngine, schema: str) -> None:
    ids = await _seed(engine, schema)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                f"UPDATE \"{schema}\".ih_credentials SET payload=NULL, key_id='k1', "
                "wrapped_dek=:cipher, nonce=:cipher, ciphertext=:cipher WHERE name='default'"
            ),
            {"cipher": b"synthetic-cipher"},
        )
    with pytest.raises(
        RuntimeError, match=r"ih_credentials.*1 строк.*identity-hub secrets convert --to plaintext"
    ) as caught:
        await migrate(engine, db_schema=schema)
    assert "synthetic-cipher" not in str(caught.value)
    async with engine.connect() as conn:
        assert await conn.scalar(text(f'SELECT version_num FROM "{schema}".ih_alembic_version')) == "0049"
        assert (
            await conn.scalar(
                text(f'SELECT fingerprint FROM "{schema}".ih_proxies WHERE id=:id'), {"id": ids["proxy"]}
            )
            == "keyed"
        )
        assert (
            await conn.scalar(text(f"""SELECT profile_payload->>'name' FROM "{schema}".ih_identities"""))
            == "Ada"
        )


async def test_downgrade_requires_empty_access_tables(engine: AsyncEngine, schema: str) -> None:
    await migrate(engine, db_schema=schema, revision="0050")
    async with engine.connect() as conn:
        await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0049"))
    await _seed(engine, schema)
    await migrate(engine, db_schema=schema, revision="0050")
    async with engine.connect() as conn:
        with pytest.raises(RuntimeError, match="пустой таблицы"):
            await conn.run_sync(lambda sync: command.downgrade(alembic_config(schema, sync), "0049"))


def test_migration_does_not_import_application_code() -> None:
    migration = import_module("identity_hub.postgres.migrations.versions.0050_remove_encryption")
    for node in ast.walk(ast.parse(getsource(migration))):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("identity_hub")
        if isinstance(node, ast.Import):
            assert all(not alias.name.startswith("identity_hub") for alias in node.names)


async def test_upgrade_recalculates_canonical_fingerprints(engine: AsyncEngine, schema: str) -> None:
    await _seed(engine, schema)
    credentials = {"password": "пароль", "extra": {"б": [1, {"a": True}], "а": None}}
    session = {"cookies": [{"domain": "пример.рф", "value": "сеанс"}], "origins": [{"local": {"я": "ю"}}]}
    async with engine.begin() as conn:
        for table, key, payload in (
            ("ih_credentials", "name", credentials),
            ("ih_sessions", "slot", session),
        ):
            await conn.execute(
                text(f"""UPDATE "{schema}".{table} SET payload=CAST(:payload AS jsonb)
                         WHERE {key} = 'default'"""),
                {"payload": json.dumps(payload)},
            )
        await conn.execute(
            text(f"""UPDATE "{schema}".ih_proxies SET host='Proxy.TEST', payload=CAST(:payload AS jsonb)
                     WHERE fingerprint='keyed'"""),
            {"payload": json.dumps({"username": "пользователь", "password": "секрет"})},
        )
    await migrate(engine, db_schema=schema)
    async with engine.connect() as conn:
        for table, key, payload in (
            ("ih_credentials", "name", credentials),
            ("ih_sessions", "slot", session),
        ):
            digest = await conn.scalar(
                text(f"""SELECT value_fingerprint FROM "{schema}".{table} WHERE {key} = 'default'""")
            )
            assert digest == value_fingerprint(payload)
        digest = await conn.scalar(
            text(f"""SELECT fingerprint FROM "{schema}".ih_proxies WHERE host='Proxy.TEST'""")
        )
        assert digest == sha256(fingerprint_value("http", "Proxy.TEST", 8080, "пользователь"))
