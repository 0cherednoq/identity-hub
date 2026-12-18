"""Команды `identity-hub geo`: скачать, сведения, путь, удалить — без сети и без хаба."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from identity_hub import geo
from identity_hub.cli import main
from tests.fixtures.mmdb import build_mmdb

pytestmark = pytest.mark.unit


@pytest.fixture
def downloads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Подменённая загрузка DB-IP: отдаёт маленькую базу и запоминает адреса."""
    urls: list[str] = []
    archive = build_mmdb(compress=True)

    async def fetch(url: str) -> bytes:
        urls.append(url)
        return archive

    monkeypatch.setattr(geo, "_urllib_fetch", fetch)
    return urls


def test_fetch_downloads_once_and_force_downloads_again(
    tmp_path: Path, downloads: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["geo", "fetch", "--dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "DBIP-Country-Lite" in out and "CC BY 4.0" in out
    assert (tmp_path / "country.mmdb").exists()
    assert len(downloads) == 1

    assert main(["geo", "fetch", "--dir", str(tmp_path)]) == 0
    assert "уже есть" in capsys.readouterr().out
    assert len(downloads) == 1

    assert main(["geo", "fetch", "--dir", str(tmp_path), "--force"]) == 0
    assert len(downloads) == 2


@pytest.mark.parametrize("force", [False, True])
def test_fetch_failure_exits_with_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], force: bool
) -> None:
    async def fetch(url: str) -> bytes:
        raise OSError("нет сети")

    monkeypatch.setattr(geo, "_urllib_fetch", fetch)

    assert main(["geo", "fetch", "--dir", str(tmp_path), *(["--force"] if force else [])]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error[geo_download_failed]") and "нет сети" in err
    assert not (tmp_path / "country.mmdb").exists()


def test_info_path_and_remove(
    tmp_path: Path,
    downloads: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(geo.GEO_DIR_ENV, str(tmp_path))

    assert main(["geo", "path"]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "country.mmdb")

    assert main(["geo", "info"]) == 1
    assert "базы нет" in capsys.readouterr().out

    assert main(["geo", "fetch"]) == 0
    capsys.readouterr()
    assert main(["geo", "info", "--dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "DBIP-Country-Lite" in out and "размер:" in out

    assert main(["geo", "remove"]) == 0
    assert "удалён" in capsys.readouterr().out
    assert not (tmp_path / "country.mmdb").exists()
    assert main(["geo", "remove"]) == 0
    assert "файла нет" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["fetch", "info", "path", "remove"])
def test_without_extra_tells_how_to_install(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "maxminddb", None)

    assert main(["geo", command]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error[geo_not_installed]") and 'pip install "identity-hub[geo]"' in err


def test_geo_without_command_is_usage_error() -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["geo"])
    assert exit_info.value.code == 2
