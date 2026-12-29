"""P9.2: поверхность argparse CLI."""

from __future__ import annotations

import pytest

from identity_hub.cli import _parser, main

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "argv,command",
    [
        (["migrate", "--url", "postgresql+asyncpg://localhost/db"], "migrate"),
        (["dispatcher", "--factory", "app:hub", "--once"], "dispatcher"),
        (["maintenance", "--factory", "app:hub", "--once"], "maintenance"),
        (["doctor", "--factory", "app:hub", "--fix"], "doctor"),
        (["doctor", "--factory", "app:hub", "renormalize", "--service", "mail"], "doctor"),
    ],
)
def test_commands_parse(argv: list[str], command: str) -> None:
    assert _parser().parse_args(argv).command == command


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip()


def test_migrate_prefers_dedicated_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """C6.2: отдельный адрес миграций (в обход PgBouncer) важнее общего адреса базы."""
    from identity_hub import cli

    monkeypatch.setenv("IDENTITY_HUB_DATABASE_URL", "postgresql+asyncpg://bouncer/app")
    monkeypatch.setenv("IDENTITY_HUB_MIGRATE_DATABASE_URL", "postgresql+asyncpg://direct/app")
    args = _parser().parse_args(["migrate"])
    assert cli._migrate_url(args) == "postgresql+asyncpg://direct/app"
    assert cli._migrate_url(_parser().parse_args(["migrate", "--url", "postgresql+asyncpg://x/y"])) == (
        "postgresql+asyncpg://x/y"
    )
    monkeypatch.delenv("IDENTITY_HUB_MIGRATE_DATABASE_URL")
    assert cli._migrate_url(args) == "postgresql+asyncpg://bouncer/app"
    monkeypatch.delenv("IDENTITY_HUB_DATABASE_URL")
    with pytest.raises(SystemExit) as stopped:  # адрес не задан — ошибка аргументов
        main(["migrate"])
    assert stopped.value.code == 2
