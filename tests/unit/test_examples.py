"""Исполняемые проверки пользовательских примеров."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from examples.account_lifecycle import run_walkthrough
from examples.telegram_service import run_example
from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).parents[2]


@pytest.mark.unit
async def test_telegram_example_runs_public_flow() -> None:
    result = await run_example()

    assert result.messages == ("message-after-0",)
    assert result.saved_cursor == 1
    assert {"identity.registered", "identity.updated"} <= set(result.event_types)


@pytest.mark.unit
def test_telegram_example_is_executable() -> None:
    completed = subprocess.run(
        [sys.executable, "examples/telegram_service.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert "messages=1 saved_cursor=1" in completed.stdout


@pytest.mark.unit
async def test_account_lifecycle_walkthrough_matches_guide() -> None:
    steps = dict((await run_walkthrough()).steps)

    assert steps == {
        "registered": "provisioning",
        "login": "challenged",
        "answer": "succeeded",
        "proxy": "True",
        "after_flood": "cooling",
        "after_ban": "banned",
        "after_restore": "good",
        "resync_banned": "sticky",
        "reconcile": "applied",
        "after_reconcile": "banned",
        "kyc_submitted": "under_review",
        "kyc_reviewed": "verified",
        "retired": "retired",
    }


async def _check_project_example(client: AsyncClient) -> None:
    """Ручка проекта и API Identity Hub отвечают по своим адресам с общим входом."""
    headers = {"Authorization": "Bearer demo-reader"}
    space_url = "/api/identity/v1/spaces/demo"
    query = {
        "service": "mailbox",
        "columns": ["external_ref", "profile.score"],
        "sort": "external_ref",
        "desc": False,
    }

    hello = await client.get("/api/hello", headers=headers)
    assert hello.status_code == 200, hello.text
    assert hello.json() == {"message": "Привет, reader!"}

    services = await client.get(f"{space_url}/services", headers=headers)
    assert services.status_code == 200, services.text
    (service,) = services.json()
    assert (service["name"], service["total"]) == ("mailbox", 3)

    accounts = await client.post(f"{space_url}/accounts/query", headers=headers, json=query)
    assert accounts.status_code == 200, accounts.text
    page = accounts.json()
    assert page["total"] == 3
    assert [(row["external_ref"], row["profile.score"]) for row in page["rows"]] == [
        ("mailbox-1", 10),
        ("mailbox-2", 20),
        ("mailbox-3", 30),
    ]

    assert (await client.get("/api/hello")).status_code == 401
    assert (await client.get(f"{space_url}/services")).status_code == 401
    assert (await client.post(f"{space_url}/accounts/query", json=query)).status_code == 401

    schema = await client.get("/api/identity/schema")
    assert schema.status_code == 200, schema.text
    assert "/v1/spaces/{space}/accounts/query" in schema.json()["paths"]


@pytest.mark.unit
@pytest.mark.timeout(10)
async def test_litestar_example_serves_project_and_identity_api(monkeypatch: pytest.MonkeyPatch) -> None:
    from examples.litestar_project.app import create_app
    from litestar.testing import AsyncTestClient

    monkeypatch.delenv("DATABASE_URL", raising=False)
    async with AsyncTestClient(app=create_app()) as client:
        await _check_project_example(client)


@pytest.mark.unit
@pytest.mark.timeout(10)
async def test_fastapi_example_serves_project_and_identity_api(monkeypatch: pytest.MonkeyPatch) -> None:
    from examples.fastapi_project.app import create_app

    monkeypatch.delenv("DATABASE_URL", raising=False)
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app), base_url="http://testserver.local") as client,
    ):
        await _check_project_example(client)
        project_paths = (await client.get("/openapi.json")).json()["paths"]
        assert set(project_paths) == {"/api/hello"}
