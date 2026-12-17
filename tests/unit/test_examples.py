"""Исполняемые проверки пользовательских примеров."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from examples.account_lifecycle import run_walkthrough
from examples.telegram_service import run_example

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


@pytest.mark.unit
@pytest.mark.timeout(10)
def test_litestar_example_serves_project_and_identity_api(monkeypatch: pytest.MonkeyPatch) -> None:
    from examples.litestar_project.app import create_app
    from litestar.testing import TestClient

    monkeypatch.delenv("DATABASE_URL", raising=False)
    headers = {"Authorization": "Bearer demo-reader"}
    space_url = "/api/identity/v1/spaces/demo"
    query = {
        "service": "mailbox",
        "columns": ["external_ref", "profile.score"],
        "sort": "external_ref",
        "desc": False,
    }

    with TestClient(app=create_app()) as client:
        hello = client.get("/api/hello", headers=headers)
        assert hello.status_code == 200, hello.text
        assert hello.json() == {"message": "Привет, reader!"}

        services = client.get(f"{space_url}/services", headers=headers)
        assert services.status_code == 200, services.text
        (service,) = services.json()
        assert (service["name"], service["total"]) == ("mailbox", 3)

        accounts = client.post(f"{space_url}/accounts/query", headers=headers, json=query)
        assert accounts.status_code == 200, accounts.text
        page = accounts.json()
        assert page["total"] == 3
        assert [(row["external_ref"], row["profile.score"]) for row in page["rows"]] == [
            ("mailbox-1", 10),
            ("mailbox-2", 20),
            ("mailbox-3", 30),
        ]

        assert client.get("/api/hello").status_code == 401
        assert client.get(f"{space_url}/services").status_code == 401
        assert client.post(f"{space_url}/accounts/query", json=query).status_code == 401

        schema = client.get("/api/identity/schema")
        assert schema.status_code == 200, schema.text
        assert "/v1/spaces/{space}/accounts/query" in schema.json()["paths"]
