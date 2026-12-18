"""Автоскачивание базы стран: `GeoDatabase.ensure` и каталог по умолчанию, без сети."""

from __future__ import annotations

import asyncio
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import platformdirs
import pytest

from identity_hub.geo import GEO_DIR_ENV, LOCK_FILE, GeoDatabase, _file_lock, default_directory
from tests.fixtures.mmdb import build_mmdb

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 18, 12, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class Fetcher:
    """Подменённая загрузка: считает запросы, отдаёт архив или ошибку."""

    def __init__(self, answer: bytes | Exception, delay: float = 0.0) -> None:
        self.answer = answer
        self.delay = delay
        self.urls: list[str] = []
        self._lock = threading.Lock()

    async def __call__(self, url: str) -> bytes:
        with self._lock:
            self.urls.append(url)
        await asyncio.sleep(self.delay)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def test_parallel_ensure_downloads_once(tmp_path: Path) -> None:
    fetch = Fetcher(build_mmdb(compress=True), delay=0.05)
    geo = GeoDatabase(tmp_path / "geo", fetch=fetch, clock=Clock())
    assert geo.country("8.8.8.8") is None

    infos = await asyncio.gather(*(geo.ensure() for _ in range(5)))

    assert len(fetch.urls) == 1
    assert all(info.available and info.last_error is None for info in infos)
    assert infos[0].last_attempt_at == NOW and not infos[0].fetching
    assert geo.country("8.8.8.8") == "US"
    assert sorted(path.name for path in geo.directory.iterdir()) == [LOCK_FILE, "country.mmdb"]


def test_ensure_from_threads_downloads_once(tmp_path: Path) -> None:
    fetch = Fetcher(build_mmdb(compress=True), delay=0.05)
    geo = GeoDatabase(tmp_path, fetch=fetch, clock=Clock())
    results: list[bool] = []

    def run() -> None:
        results.append(asyncio.run(geo.ensure()).available)

    threads = [threading.Thread(target=run) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert results == [True, True, True]
    assert len(fetch.urls) == 1


async def test_other_process_holding_lock_is_awaited(tmp_path: Path) -> None:
    """Второй процесс (здесь второй объект на тот же каталог) ждёт блокировку и не качает заново."""
    other = GeoDatabase(tmp_path, fetch=Fetcher(OSError("не нужен")), clock=Clock())
    fetch = Fetcher(OSError("сеть не нужна"))
    geo = GeoDatabase(tmp_path, fetch=fetch, clock=Clock())

    async with _file_lock(tmp_path / LOCK_FILE):
        waiting = asyncio.create_task(geo.ensure())
        await asyncio.sleep(0.1)
        assert not waiting.done() and geo.info().fetching
        await other.install(build_mmdb())

    info = await asyncio.wait_for(waiting, 5)
    assert info.available and info.last_error is None
    assert fetch.urls == []


async def test_failure_is_remembered_and_retried_after_an_hour(tmp_path: Path) -> None:
    clock = Clock()
    fetch = Fetcher(OSError("нет сети"))
    geo = GeoDatabase(tmp_path, fetch=fetch, clock=clock)

    info = await geo.ensure()

    assert not info.available and info.last_attempt_at == NOW
    assert info.last_error is not None and "нет сети" in info.last_error
    assert len(fetch.urls) == 2  # текущий и прошлый месяц
    assert geo.country("8.8.8.8") is None

    clock.now = NOW + timedelta(minutes=59)
    assert (await geo.ensure()).last_attempt_at == NOW
    assert len(fetch.urls) == 2

    clock.now = NOW + timedelta(hours=1)
    fetch.answer = build_mmdb(compress=True)
    info = await geo.ensure()
    assert info.available and info.last_error is None and info.last_attempt_at == clock.now
    assert len(fetch.urls) == 3


async def test_existing_file_needs_no_network(tmp_path: Path) -> None:
    fetch = Fetcher(AssertionError("сеть не нужна"))
    geo = GeoDatabase(tmp_path, fetch=fetch, clock=Clock())
    await geo.install(build_mmdb())

    info = await geo.ensure()

    assert info.available and info.last_attempt_at is None
    assert fetch.urls == []


async def test_install_clears_last_error(tmp_path: Path) -> None:
    geo = GeoDatabase(tmp_path, fetch=Fetcher(OSError("нет сети")), clock=Clock())
    assert (await geo.ensure()).last_error is not None

    info = await geo.install(build_mmdb())

    assert info.available and info.last_error is None


def test_default_directory_from_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(GEO_DIR_ENV, str(tmp_path / "geo"))

    assert default_directory() == tmp_path / "geo"
    geo = GeoDatabase()
    assert geo.path == tmp_path / "geo" / "country.mmdb"
    assert not geo.directory.exists()  # каталог создаётся при скачивании


def test_default_directory_in_user_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(GEO_DIR_ENV, raising=False)
    calls: list[tuple[str, object]] = []

    def user_cache_dir(name: str, appauthor: object = None) -> str:
        calls.append((name, appauthor))
        return str(tmp_path / "cache")

    monkeypatch.setattr(platformdirs, "user_cache_dir", user_cache_dir)

    assert default_directory() == tmp_path / "cache" / "geo"
    assert calls == [("identity-hub", False)]


def test_without_extra_explains_installation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "maxminddb", None)

    with pytest.raises(ImportError, match=r'pip install "identity-hub\[geo\]"'):
        GeoDatabase("unused")
