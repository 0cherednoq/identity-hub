"""Источники, клиентский черновик и фоновые прогоны через HTTP."""

import asyncio
from dataclasses import asdict, replace
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import BadZipFile, ZipFile

import pytest
from pydantic import Base64Bytes, BaseModel, Field, field_validator

from identity_hub import IdentityHub, ImportProblem, ImportRecord, OnExisting, SecretRef, Service
from identity_hub.domain.credentials import CredentialInput
from identity_hub.sources import Upload
from identity_hub.testing import MemoryStore
from identity_hub.web import Principal, create_identity_api

SPACE = "/v1/spaces/main"
SOURCES = f"{SPACE}/services/example/sources"
IMPORTS = f"{SPACE}/imports"
READ = {"x-user": "read"}
WRITE = {"x-user": "write"}
BINARY = b"\x00\xff"
BINARY_JSON = {"$identity_hub.base64": "AP8="}


class Profile(BaseModel):
    name: str


class Credentials(BaseModel):
    login: str
    password: str


class Session(BaseModel):
    token: str
    meta: dict = Field(default_factory=dict)

    @field_validator("token", mode="before")
    @classmethod
    def parse_token(cls, value):
        return value.hex() if isinstance(value, bytes) else value


class ArchiveSession(BaseModel):
    token: bytes
    meta: dict


class Base64Session(BaseModel):
    token: Base64Bytes


def source_record(ref: str) -> ImportRecord:
    return ImportRecord(
        external_ref=ref,
        profile={"name": "Исходное имя"},
        tags=frozenset({"archive"}),
        labels={"group": 42},
        credentials={"login": ref, "password": "пароль"},
        credential_records=[
            CredentialInput(
                "backup",
                Credentials(login="backup", password="резерв"),
                public_value={"purpose": "recovery"},
                expires_at=datetime(2040, 1, 1, tzinfo=UTC),
            )
        ],
        sessions={
            "default": ArchiveSession(token=BINARY, meta={"key": "текст источника"}),
            "raw": ArchiveSession(token=BINARY, meta={}),
            "base64": Base64Session(token=b"YWJj") if ref == "keep" else {"token": b"YWJj"},
        },
    )


class ArchiveSource:
    title = "Архив"
    accepts = (".zip",)
    options = None

    def __init__(self) -> None:
        self.paths: list[Path] = []

    async def read(self, upload: Upload, options: BaseModel | None):
        for path in upload.files:
            self.paths.append(path)
            try:
                with ZipFile(path) as archive:
                    for ref in archive.namelist():
                        yield source_record(ref)
            except BadZipFile:
                yield ImportProblem(path.name, "битый архив")


class Options(BaseModel):
    ref: str
    slow: bool = False


class ParameterSource:
    title = "По параметрам"
    accepts: tuple[str, ...] = ()
    options = Options

    async def read(self, upload: Upload, options: BaseModel | None):
        assert isinstance(options, Options) and not upload.files
        yield source_record(options.ref)
        if options.slow:
            await asyncio.sleep(5)


class BrokenSource:
    title = "С ошибкой"
    accepts: tuple[str, ...] = ()
    options = None

    async def read(self, upload: Upload, options: BaseModel | None):
        yield source_record("partial")
        raise RuntimeError("ошибка источника")


class LegacyImporter:
    def can_import(self, path: Path) -> bool:
        return path.suffix == ".txt"

    def read(self, path: Path):
        return [source_record(path.read_text(encoding="utf-8"))]


def make_service(archive: ArchiveSource) -> Service:
    return Service(
        name="example",
        title="Example",
        profile=Profile,
        credentials=Credentials,
        credential_kinds={"backup": Credentials},
        session=Session,
        session_slots={"base64": Base64Session, "raw": ArchiveSession},
        sources=(archive, ParameterSource(), BrokenSource()),
        importers=(LegacyImporter(),),
    )


def auth(request):
    if user := request.headers.get("x-user"):
        return Principal("Оператор", frozenset({user}), frozenset({"main", "missing"}))
    return None


def archive_bytes() -> bytes:
    stream = BytesIO()
    with ZipFile(stream, mode="w") as archive:
        archive.writestr("keep", "")
        archive.writestr("exclude", "")
    return stream.getvalue()


@pytest.mark.parametrize("unlimited", [False, True])
async def test_import_proxy_capacity(api_client, account_backend, unlimited):
    async with IdentityHub(**account_backend, services=[make_service(ArchiveSource())]) as hub:
        space = await hub.spaces.ensure("main", "Основное")
        app = create_identity_api(hub=hub, auth=auth)
        body = {
            "service": "example",
            "records": [
                {
                    "external_ref": "proxy-import",
                    "profile": {"name": "Импорт"},
                    "proxy": "http://gate.example:80",
                }
            ],
        }
        if unlimited:
            body["max_identities"] = None
        async with api_client(app) as client:
            response = await client.post(f"{IMPORTS}/run", headers=WRITE, json=body)
        assert response.status_code == 200, response.text
        assert len(response.json()["created"]) == 1 and not response.json()["failed"]
        (proxy,) = (await space.proxies.list()).items
        assert proxy.max_identities == (None if unlimited else 3)


async def test_edit_and_import_matches_library(api_client, account_backend):
    archive = ArchiveSource()
    async with IdentityHub(**account_backend, services=[make_service(archive)]) as hub:
        space = await hub.spaces.ensure("main", "Основное")
        app = create_identity_api(hub=hub, auth=auth)
        async with api_client(app) as client:
            response = await client.get(SOURCES, headers=READ)
            assert response.status_code == 200
            sources = response.json()
            assert sources[0] == {"index": 0, "title": "Архив", "accepts": [".zip"], "options": None}
            assert sources[1]["options"] == Options.model_json_schema()
            assert sources[3] == {"index": 3, "title": "Файлы", "accepts": [], "options": None}

            response = await client.post(
                f"{SOURCES}/0/read",
                headers=WRITE,
                files=[("files", ("good.zip", archive_bytes())), ("files", ("bad.zip", b"broken"))],
            )
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            result = response.json()
            assert result["problems"] == [{"source": "bad.zip", "message": "битый архив"}]
            assert [path.name for path in archive.paths] == ["good.zip", "bad.zip"]
            assert all(not path.parent.exists() for path in archive.paths)
            keep, exclude = result["records"]
            assert (keep["row"], exclude["row"]) == (1, 2)
            assert keep["credentials"] == {"login": "keep", "password": "пароль"}
            assert keep["credential_records"][0]["value"]["password"] == "резерв"
            assert keep["sessions"]["default"] == {
                "token": BINARY_JSON,
                "meta": {"key": "текст источника"},
            }
            assert keep["sessions"]["raw"] == {"token": BINARY_JSON, "meta": {}}
            assert keep["sessions"]["base64"] == {"token": {"$identity_hub.base64": "YWJj"}}
            assert exclude["sessions"]["base64"] == keep["sessions"]["base64"]
            keep["profile"]["name"] = "Исправленное имя"
            draft = {"service": "example", "records": [keep], "on_existing": "skip"}
            edited = replace(
                source_record("keep"),
                profile={"name": "Исправленное имя"},
                sessions={
                    "default": {"token": BINARY, "meta": {"key": "текст источника"}},
                    "raw": {"token": BINARY, "meta": {}},
                    "base64": {"token": b"YWJj"},
                },
            )
            direct_check = await space.imports.check(service="example", records=[edited])
            response = await client.post(f"{IMPORTS}/check", headers=READ, json=draft)
            assert response.status_code == 200, response.text
            assert response.json() == {
                "records": [{**asdict(direct_check.records[0]), "errors": [], "changed_fields": []}],
                "problems": [],
            }
            response = await client.post(f"{IMPORTS}/run", headers=WRITE, json=draft)
            assert response.status_code == 200, response.text
            report = response.json()
            assert report["failed"] == []
            assert len(report["created"]) == 1
            created_id = UUID(report["created"][0])
            identity = await space.identities.get(created_id)
            assert identity.auth.value == "no_session"

            second = await space.imports.run(
                service="example",
                records=[replace(edited, external_ref="direct")],
                verify_sessions=True,
                actor="Оператор",
            )
            assert len(second.created) == 1 and second.failed == []
            http_card = await space.identities.card(created_id)
            direct_card = await space.identities.card(second.created[0])
            assert http_card.identity.profile == direct_card.identity.profile == edited.profile
            access = await space.secrets.access(created_id)
            direct_access = await space.secrets.access(second.created[0])
            assert (
                {item.slot: item.value for item in access.sessions}
                == {item.slot: item.value for item in direct_access.sessions}
                == {
                    "default": {"token": "00ff", "meta": {"key": "текст источника"}},
                    "raw": {"token": BINARY_JSON, "meta": {}},
                    "base64": {"token": {"$identity_hub.base64": "YWJj"}},
                }
            )
            assert {item.value["password"] for item in access.credentials} == {"пароль", "резерв"}
            again = await space.imports.run(service="example", records=[edited], actor="Оператор")
            result = await client.post(f"{IMPORTS}/run", headers=WRITE, json=draft)
            assert result.json()["skipped"] == [list(item) for item in again.skipped]

            response = await client.post(
                f"{IMPORTS}/stage", headers=WRITE, json={**draft, "records": [exclude]}
            )
            assert response.status_code == 202, response.text
            await hub.dispatcher.drain()
            background = await space.imports.get(UUID(response.json()["id"]))
            assert (background.created, background.failed) == (1, 0)
            staged = await space.identities.get_by_ref("example", exclude["external_ref"])
            staged_access = await space.secrets.access(staged.id)
            assert {item.slot: item.value for item in staged_access.sessions} == {
                item.slot: item.value for item in access.sessions
            }
            for identity_id in (created_id, staged.id):
                for slot, expected in (("raw", BINARY), ("base64", b"abc")):
                    secret = await space.secrets.reveal(
                        identity_id, SecretRef.session(slot), actor="тест", reason="проверка"
                    )
                    assert secret["token"] == expected


async def test_sources_without_files_and_partial_errors(api_client):
    async with IdentityHub(store=MemoryStore(), services=[make_service(ArchiveSource())]) as hub:
        await hub.spaces.ensure("main", "Основное")
        async with api_client(create_identity_api(hub=hub, auth=auth)) as client:
            response = await client.post(
                f"{SOURCES}/1/read",
                headers=WRITE,
                files={"options": (None, '{"ref":"options"}')},
            )
            assert response.status_code == 200, response.text
            assert [row["external_ref"] for row in response.json()["records"]] == ["options"]
            response = await client.post(
                f"{SOURCES}/1/read?timeout=0.1",
                headers=WRITE,
                files={"options": (None, '{"ref":"timeout","slow":true}')},
            )
            assert response.status_code == 200, response.text
            assert [row["external_ref"] for row in response.json()["records"]] == ["timeout"]
            assert response.json()["problems"][0]["message"] == "превышен предел времени чтения"
            response = await client.post(f"{SOURCES}/2/read", headers=WRITE, files={"options": (None, "{}")})
            assert response.status_code == 200, response.text
            assert [row["external_ref"] for row in response.json()["records"]] == ["partial"]
            assert response.json()["problems"][0]["source"] == "С ошибкой: partial"
            assert response.json()["problems"][0]["message"]
            response = await client.post(
                f"{SOURCES}/3/read", headers=WRITE, files={"files": ("legacy.txt", b"legacy")}
            )
            assert response.status_code == 200, response.text
            assert [row["external_ref"] for row in response.json()["records"]] == ["legacy"]


async def test_stage_runs_and_cancel(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[make_service(ArchiveSource())]) as hub:
        space = await hub.spaces.ensure("main", "Основное")
        app = create_identity_api(hub=hub, auth=auth)
        async with api_client(app) as client:
            old = ImportRecord("staged", profile={"name": "Имя"}, sessions={"default": {"token": "old"}})
            original = await space.imports.run(
                service="example", records=[old], actor="старый", verify_sessions=False
            )
            draft = {
                "service": "example",
                "source": "анкета",
                "records": [
                    {
                        "external_ref": "staged",
                        "profile": {"name": "Имя"},
                        "sessions": {"default": {"token": BINARY_JSON}},
                    }
                ],
                "on_existing": "merge",
                "merge_sessions": "replace",
            }
            response = await client.post(f"{IMPORTS}/stage", headers=WRITE, json=draft)
            assert response.status_code == 202, response.text
            run_id = response.json()["id"]
            response = await client.get(f"{IMPORTS}/runs/{run_id}", headers=READ)
            assert response.status_code == 200, response.text
            before = response.json()
            assert before["actor"] == "Оператор" and before["source"] == "анкета"
            assert before["verify_sessions"] is True

            await hub.dispatcher.drain()
            response = await client.get(f"{IMPORTS}/runs?limit=1", headers=READ)
            assert response.status_code == 200, response.text
            [finished] = response.json()
            assert finished["id"] == run_id
            assert finished["state"] == "succeeded" and finished["updated"] == 1
            assert finished["report"] == (await space.imports.get(UUID(run_id))).report
            assert await space.secrets.reveal(
                original.created[0], SecretRef.session("default"), actor="тест", reason="проверка"
            ) == {"token": "00ff", "meta": {}}

            response = await client.post(
                f"{IMPORTS}/stage", headers=WRITE, json={**draft, "verify_login": False}
            )
            cancelling = response.json()["id"]
            assert cancelling != run_id
            response = await client.post(f"{IMPORTS}/runs/{cancelling}/cancel", headers=WRITE)
            assert response.status_code == 200, response.text
            assert response.json() == {"cancelled": True}
            response = await client.get(f"{IMPORTS}/runs/{cancelling}", headers=READ)
            assert response.json()["state"] == "cancelled"
            assert response.json()["verify_sessions"] is False


async def test_run_and_stage_update(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[make_service(ArchiveSource())]) as hub:
        space = await hub.spaces.ensure("main", "Основное")
        original = await space.imports.run(
            service="example",
            records=[ImportRecord("patch", profile={"name": "Имя"}, note="Заметка")],
            actor="тест",
        )
        [identity_id] = original.created
        draft = {"service": "example", "on_existing": "update"}
        async with api_client(create_identity_api(hub=hub, auth=auth)) as client:
            response = await client.post(
                f"{IMPORTS}/run",
                headers=WRITE,
                json={**draft, "records": [{"external_ref": "patch", "profile": {"name": "Новое имя"}}]},
            )
            assert response.status_code == 200, response.text
            assert response.json()["updated"] == [str(identity_id)]
            response = await client.post(
                f"{IMPORTS}/stage",
                headers=WRITE,
                json={
                    **draft,
                    "records": [{"external_ref": "patch", "id": str(identity_id), "clear": ["note"]}],
                },
            )
            assert response.status_code == 202, response.text

        await hub.dispatcher.drain()
        staged = await space.imports.get(UUID(response.json()["id"]))
        assert (staged.on_existing, staged.created, staged.updated, staged.failed) == ("update", 0, 1, 0)
        identity = await space.identities.get(identity_id)
        assert identity.profile == {"name": "Новое имя"}
        assert identity.note is None


async def test_import_errors_and_body_limit(api_client):
    draft = {"service": "example", "records": [{"external_ref": "test"}]}
    async with IdentityHub(store=MemoryStore(), services=[make_service(ArchiveSource())]) as hub:
        await hub.spaces.ensure("main", "Основное")
        await hub.spaces.ensure("other", "Другое")
        app = create_identity_api(hub=hub, auth=auth, max_upload_bytes=1024, include={"imports"})
        async with api_client(app) as client:
            unknown = uuid4()
            for response, expected in [
                (await client.get(SOURCES), 401),
                (await client.get(SOURCES.replace("/main/", "/other/"), headers=READ), 403),
                (await client.get(SOURCES.replace("/main/", "/missing/"), headers=READ), 404),
                (await client.get(SOURCES.replace("/example/", "/unknown/"), headers=READ), 404),
                (await client.get(f"{SPACE}/accounts/{unknown}", headers=READ), 404),
                (await client.get(f"{IMPORTS}/runs/{unknown}", headers=READ), 404),
                (await client.post(f"{IMPORTS}/runs/{unknown}/cancel", headers=WRITE), 404),
                (await client.post(f"{IMPORTS}/run", headers=READ, json=draft), 403),
                (await client.post(f"{IMPORTS}/check", headers=WRITE, json=draft), 403),
                (
                    await client.post(
                        f"{IMPORTS}/check", headers=READ, json={**draft, "on_existing": "unknown"}
                    ),
                    422,
                ),
            ]:
                assert response.status_code == expected, response.text
                assert {"code", "message", "details"} == response.json()["error"].keys()

            for mode in OnExisting:
                response = await client.post(
                    f"{IMPORTS}/check", headers=READ, json={**draft, "on_existing": mode.value}
                )
                assert response.status_code == 200, response.text

            for path, options, headers, expected in [
                ("0/read", "{}", READ, 403),
                ("99/read", "{}", WRITE, 404),
                ("1/read", "{broken", WRITE, 422),
                ("1/read", "{}", WRITE, 422),
                ("1/read?timeout=301", '{"ref":"foo"}', WRITE, 422),
            ]:
                response = await client.post(
                    f"{SOURCES}/{path}", headers=headers, files={"options": (None, options)}
                )
                assert response.status_code == expected, response.text

            response = await client.post(
                f"{SOURCES}/0/read", headers=WRITE, files={"files": ("../invalid.zip", b"test")}
            )
            assert response.status_code == 422, response.text
            response = await client.post(
                f"{SOURCES}/0/read", headers=WRITE, files={"files": ("large.zip", b"a" * 1024)}
            )
            assert response.status_code == 413, response.text
            assert response.json()["error"]["code"] == "payload_too_large"

            async def chunks():
                yield b'{"service":"example","records":[]}'
                yield b" " * 1024

            response = await client.post(
                f"{IMPORTS}/check", headers={**READ, "content-type": "application/json"}, content=chunks()
            )
            assert response.status_code == 413, response.text
            assert response.json()["error"]["code"] == "payload_too_large"
