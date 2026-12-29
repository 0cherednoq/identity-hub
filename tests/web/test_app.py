"""Контракт встраиваемого HTTP API."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from litestar import Request, post
from litestar.params import JSONBody
from scripts import openapi_snapshot as snapshot

from identity_hub import IdentityHub
from identity_hub.errors import (
    AlreadyExists,
    ConcurrentModification,
    IdempotencyConflict,
    NotFound,
    OperationNotAllowed,
    RevisionConflict,
    StorageError,
    TransitionNotAllowed,
    ValidationFailed,
)
from identity_hub.testing import MemoryStore
from identity_hub.web import Principal, create_identity_api
from identity_hub.web._auth import require_principal


@pytest.fixture
def memory_hub() -> IdentityHub:
    return IdentityHub(store=MemoryStore())


@pytest.mark.parametrize(
    ("principal", "status", "payload"),
    [
        (
            Principal("Оператор"),
            200,
            {"name": "Оператор", "analytics": "off", "permissions": ["read"], "spaces": None},
        ),
        (
            Principal("Оператор", frozenset({"write", "read"}), frozenset({"test", "prod"})),
            200,
            {
                "name": "Оператор",
                "analytics": "off",
                "permissions": ["read", "write"],
                "spaces": ["prod", "test"],
            },
        ),
        (None, 401, {"error": {"code": "unauthorized", "message": "Требуется вход", "details": []}}),
        (
            Principal("Оператор", frozenset({"write"})),
            403,
            {"error": {"code": "forbidden", "message": "Доступ запрещён", "details": []}},
        ),
    ],
)
async def test_me(memory_hub, api_client, principal, status, payload):
    def auth(request: Request[Any, Any, Any]) -> Principal | None:
        assert isinstance(request, Request)
        assert request.headers["x-project"] == "test"
        return principal

    app = create_identity_api(hub=memory_hub, auth=auth, include=set())
    async with api_client(app) as client:
        response = await client.get("/v1/me", headers={"x-project": "test"})
    assert response.status_code == status
    assert response.json() == payload


async def test_write_permission_and_request_parsing(memory_hub, api_client):
    async def auth(request: Request[Any, Any, Any]) -> Principal:
        return Principal("Оператор", frozenset({request.headers["x-permission"]}))

    @post("/v1/test")
    async def write(request: Request[Any, Any, Any], data: JSONBody[dict[str, int]]) -> dict[str, int]:
        await require_principal(auth, request, "write")
        return data

    app = create_identity_api(hub=memory_hub, auth=auth)
    app.register(write)
    async with api_client(app) as client:
        response = await client.post("/v1/test", headers={"x-permission": "read"}, json={"value": 1})
        assert response.status_code == 403
        assert response.json() == {
            "error": {"code": "forbidden", "message": "Доступ запрещён", "details": []}
        }
        response = await client.post("/v1/test", headers={"x-permission": "write"}, json={"value": 1})
        assert response.status_code == 201
        assert response.json() == {"value": 1}
        response = await client.post(
            "/v1/test",
            headers={"x-permission": "write", "content-type": "application/json"},
            content=b"{broken",
        )
        assert response.status_code == 400
        assert response.json() == {
            "error": {"code": "bad_request", "message": "Некорректный запрос", "details": []}
        }
        response = await client.post("/v1/test", headers={"x-permission": "write"}, json={"value": []})
        assert response.status_code == 400
        assert response.json() == {
            "error": {"code": "bad_request", "message": "Некорректный запрос", "details": []}
        }


@pytest.mark.parametrize(
    ("exc", "status", "code", "details"),
    [
        (NotFound("сервис", "missing"), 404, "not_found", []),
        (
            ValidationFailed("Неверные поля", [{"field": "title"}]),
            422,
            "validation_error",
            [{"field": "title"}],
        ),
        (AlreadyExists("сервис", "test"), 409, "already_exists", []),
        (ConcurrentModification("сервис", "test"), 409, "concurrent_modification", []),
        (RevisionConflict("сервис", "test"), 409, "revision_conflict", []),
        (IdempotencyConflict("create"), 409, "idempotency_conflict", []),
        (OperationNotAllowed("create", []), 409, "operation_not_allowed", []),
        (TransitionNotAllowed("auth", "a", "b"), 409, "invalid_transition", []),
        (StorageError("08006"), 500, "internal", []),
        (RuntimeError("сбой приложения"), 500, "internal", []),
    ],
)
async def test_error_response(memory_hub, api_client, caplog, exc, status, code, details):
    def auth(_request):
        raise exc

    app = create_identity_api(hub=memory_hub, auth=auth)
    async with api_client(app) as client:
        response = await client.get("/v1/me")
    assert response.status_code == status
    message = "Внутренняя ошибка" if status == 500 else str(exc)
    assert response.json() == {"error": {"code": code, "message": message, "details": details}}
    if status == 500:
        assert str(exc) in caplog.text
        assert "Traceback" in caplog.text


@pytest.mark.parametrize(
    "options", [{"include": [], "exclude": []}, {"include": ["typo"]}, {"exclude": ["typo"]}]
)
def test_invalid_sections(memory_hub, options):
    with pytest.raises(ValueError):
        create_identity_api(hub=memory_hub, auth=lambda request: None, **options)


@pytest.mark.parametrize("enabled", [True, False])
async def test_openapi(memory_hub, api_client, enabled):
    auth = AsyncMock(side_effect=AssertionError("Описание открывается без входа"))
    app = create_identity_api(hub=memory_hub, auth=auth, include=set(), openapi=enabled)
    async with api_client(app) as client:
        root = await client.get("/schema")
        schema = await client.get("/schema/openapi.json")
        missing = await client.get("/schema/missing")
    assert missing.status_code == 404
    assert missing.json() == {"error": {"code": "not_found", "message": "Ручка не найдена", "details": []}}
    if enabled:
        assert root.status_code == schema.status_code == 200
        document = schema.json()
        assert root.json() == document
        assert set(document["paths"]) == {"/v1/me"}
        assert set(document["components"]["schemas"]["MeResponse"]["properties"]) == {
            "analytics",
            "name",
            "permissions",
            "spaces",
        }
    else:
        for response in (root, schema):
            assert response.status_code == 404
            assert response.json() == {
                "error": {"code": "not_found", "message": "Ручка не найдена", "details": []}
            }
    auth.assert_not_called()


@pytest.mark.parametrize("api_client", ["litestar", "fastapi"], indirect=True)
async def test_project_route_and_schema_are_separate(memory_hub, api_client):
    def auth(request):
        if request.headers.get("x-identity-token") == "identity-key":
            return Principal("Оператор")
        return None

    app = create_identity_api(hub=memory_hub, auth=auth, include=set())
    async with api_client(app) as client:
        project_url = "http://testserver.local/project"
        project_auth = {"x-project-token": "project-key"}
        identity_auth = {"x-identity-token": "identity-key"}
        assert (await client.get(project_url, headers=identity_auth)).status_code == 401
        assert (await client.get("/v1/me", headers=project_auth)).status_code == 401
        assert (await client.get(project_url, headers=project_auth)).json() == {"owner": "project"}
        assert (await client.get("/v1/me", headers=identity_auth)).json()["name"] == "Оператор"
        parent_schema = (await client.get("http://testserver.local/schema/openapi.json")).json()
        identity_schema = (await client.get("/schema")).json()
        assert set(parent_schema["paths"]) == {"/project"}
        assert set(identity_schema["paths"]) == {"/v1/me"}


async def test_project_owns_hub_lifespan(memory_hub, api_client, monkeypatch):
    await memory_hub.start()
    start = AsyncMock(wraps=memory_hub.start)
    close = AsyncMock(wraps=memory_hub.aclose)
    monkeypatch.setattr(memory_hub, "start", start)
    monkeypatch.setattr(memory_hub, "aclose", close)
    app = create_identity_api(hub=memory_hub, auth=lambda request: Principal("Оператор"))
    async with api_client(app) as client:
        assert (await client.get("/v1/me")).status_code == 200
    start.assert_not_called()
    close.assert_not_called()
    await memory_hub.aclose()


async def test_openapi_does_not_depend_on_mount(memory_hub, api_client):
    app = create_identity_api(hub=memory_hub, auth=lambda request: None)
    async with api_client(app) as client:
        response = await client.get("/schema/openapi.json")
    assert response.status_code == 200, response.text
    # Litestar создаёт примеры случайными, поэтому описание сравнивается без них.
    assert snapshot.without_generated_examples(response.json()) == snapshot.current_openapi()


async def test_fastapi_server_root_path(memory_hub):
    """Сервер за прокси передаёт свой префикс в root_path, как uvicorn --root-path."""
    project = FastAPI()
    project.mount("/api/identity", create_identity_api(hub=memory_hub, auth=lambda request: None))
    transport = ASGITransport(project, root_path="/proxy")
    async with AsyncClient(
        transport=transport, base_url="http://testserver.local/proxy/api/identity/"
    ) as client:
        me = await client.get("v1/me")
        schema = await client.get("schema/openapi.json")
    assert me.status_code == 401
    assert me.json()["error"]["code"] == "unauthorized"
    assert schema.status_code == 200
    assert "/v1/me" in schema.json()["paths"]
