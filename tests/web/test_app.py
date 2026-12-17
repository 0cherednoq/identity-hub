"""Контракт встраиваемого HTTP API."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from litestar import Request, post
from litestar.params import JSONBody
from litestar.testing import AsyncTestClient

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
        (Principal("Оператор"), 200, {"name": "Оператор", "permissions": ["read"], "spaces": None}),
        (
            Principal("Оператор", frozenset({"write", "read"}), frozenset({"test", "prod"})),
            200,
            {"name": "Оператор", "permissions": ["read", "write"], "spaces": ["prod", "test"]},
        ),
        (None, 401, {"error": {"code": "unauthorized", "message": "Требуется вход", "details": []}}),
        (
            Principal("Оператор", frozenset({"write"})),
            403,
            {"error": {"code": "forbidden", "message": "Доступ запрещён", "details": []}},
        ),
    ],
)
async def test_me(memory_hub, principal, status, payload):
    def auth(request: Request[Any, Any, Any]) -> Principal | None:
        assert isinstance(request, Request)
        assert request.headers["x-project"] == "test"
        return principal

    app = create_identity_api(hub=memory_hub, auth=auth, include=set())
    async with AsyncTestClient(app) as client:
        response = await client.get("/v1/me", headers={"x-project": "test"})
    assert response.status_code == status
    assert response.json() == payload


async def test_write_permission_and_request_parsing(memory_hub):
    async def auth(request: Request[Any, Any, Any]) -> Principal:
        return Principal("Оператор", frozenset({request.headers["x-permission"]}))

    @post("/v1/test")
    async def write(request: Request[Any, Any, Any], data: JSONBody[dict[str, int]]) -> dict[str, int]:
        await require_principal(auth, request, "write")
        return data

    app = create_identity_api(hub=memory_hub, auth=auth)
    app.register(write)
    async with AsyncTestClient(app) as client:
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
async def test_error_response(memory_hub, caplog, exc, status, code, details):
    def auth(_request):
        raise exc

    app = create_identity_api(hub=memory_hub, auth=auth)
    async with AsyncTestClient(app, raise_server_exceptions=False) as client:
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
async def test_openapi(memory_hub, enabled):
    auth = AsyncMock(side_effect=AssertionError("Описание открывается без входа"))
    app = create_identity_api(hub=memory_hub, auth=auth, openapi=enabled)
    async with AsyncTestClient(app) as client:
        ui = await client.get("/schema")
        schema = await client.get("/schema/openapi.json")
    if enabled:
        assert ui.status_code == schema.status_code == 200
        document = schema.json()
        assert set(document["paths"]) == {"/v1/me"}
        assert set(document["components"]["schemas"]["MeResponse"]["properties"]) == {
            "name",
            "permissions",
            "spaces",
        }
    else:
        for response in (ui, schema):
            assert response.status_code == 404
            assert response.json() == {
                "error": {"code": "not_found", "message": "Ручка не найдена", "details": []}
            }
    auth.assert_not_called()


async def test_project_owns_hub_lifespan(memory_hub, monkeypatch):
    await memory_hub.start()
    start = AsyncMock(wraps=memory_hub.start)
    close = AsyncMock(wraps=memory_hub.aclose)
    monkeypatch.setattr(memory_hub, "start", start)
    monkeypatch.setattr(memory_hub, "aclose", close)
    app = create_identity_api(hub=memory_hub, auth=lambda request: Principal("Оператор"))
    async with AsyncTestClient(app) as client:
        assert (await client.get("/v1/me")).status_code == 200
    start.assert_not_called()
    close.assert_not_called()
    await memory_hub.aclose()
