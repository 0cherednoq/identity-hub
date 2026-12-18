"""Автоскачивание базы стран HTTP-приложением: в фоне, без задержки старта, в трёх способах подключения."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from tests.fixtures.mmdb import build_mmdb

from identity_hub import IdentityHub
from identity_hub import geo as geo_module
from identity_hub.geo import GEO_DIR_ENV
from identity_hub.testing import MemoryStore
from identity_hub.web import Principal, create_identity_api

USER = {"x-user": "operator"}


def auth(request):
    if request.headers.get("x-user") != "operator":
        return None
    return Principal("Оператор", frozenset({"read", "write"}))


async def wait_for(condition) -> None:
    """Дождаться фонового скачивания: оно идёт в другой задаче, события у него нет."""
    async with asyncio.timeout(5):
        while True:
            if condition():
                return
            await asyncio.sleep(0.01)


async def test_default_directory_is_fetched_in_background(
    api_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = build_mmdb(compress=True)
    release = asyncio.Event()
    urls: list[str] = []

    async def fetch(url: str) -> bytes:
        urls.append(url)
        await release.wait()
        return archive

    monkeypatch.setattr(geo_module, "_urllib_fetch", fetch)
    monkeypatch.setenv(GEO_DIR_ENV, str(tmp_path / "geo"))
    async with IdentityHub(store=MemoryStore()) as hub:
        await hub.spaces.ensure("main", "Основное")
        app = create_identity_api(hub=hub, auth=auth, geo=True)
        # Старт и первый запрос не ждут скачивания: оно отпущено только после ответа.
        async with asyncio.timeout(5), api_client(app) as client:
            first = await client.get("v1/geo", headers=USER)
            assert first.status_code == 200, first.text
            assert first.json()["configured"] and not first.json()["available"]
            await wait_for(lambda: bool(urls))

            release.set()
            await wait_for(lambda: (tmp_path / "geo" / "country.mmdb").exists())
            await asyncio.sleep(0)
            info = (await client.get("v1/geo", headers=USER)).json()
            assert info["available"] and info["last_error"] is None and not info["fetching"]
            assert info["last_attempt_at"] is not None

            body = {"group": "g", "items": [{"url": "http://8.8.8.8:80"}]}
            check = await client.post("v1/spaces/main/geo/proxies/check", headers=USER, json=body)
            assert check.json()["items"][0]["country"] == "US"
    assert len(urls) == 1


async def test_auto_fetch_can_be_disabled(api_client, tmp_path: Path) -> None:
    async def fetch(url: str) -> bytes:
        raise AssertionError("автоскачивание выключено")

    geo = geo_module.GeoDatabase(tmp_path, fetch=fetch)
    async with IdentityHub(store=MemoryStore()) as hub:
        app = create_identity_api(hub=hub, auth=auth, geo=geo, geo_auto_fetch=False)
        async with api_client(app) as client:
            for _ in range(2):
                info = (await client.get("v1/geo", headers=USER)).json()
                assert info["configured"] and info["last_attempt_at"] is None
                await asyncio.sleep(0.01)
    assert geo.info().last_attempt_at is None
    assert os.listdir(tmp_path) == []


async def test_failed_background_fetch_is_shown(api_client, tmp_path: Path) -> None:
    async def fetch(url: str) -> bytes:
        raise OSError("нет сети")

    geo = geo_module.GeoDatabase(tmp_path, fetch=fetch)
    async with IdentityHub(store=MemoryStore()) as hub:
        app = create_identity_api(hub=hub, auth=auth, geo=geo)
        async with api_client(app) as client:
            await client.get("v1/geo", headers=USER)
            await wait_for(lambda: geo.info().last_error is not None)
            info = (await client.get("v1/geo", headers=USER)).json()
            assert not info["available"] and "нет сети" in info["last_error"]
            body = {"group": "g", "items": [{"url": "http://8.8.8.8:80"}]}
            await hub.spaces.ensure("main", "Основное")
            check = await client.post("v1/spaces/main/geo/proxies/check", headers=USER, json=body)
            assert check.status_code == 200 and check.json()["items"][0]["country"] is None


async def test_startup_does_not_wait_and_shutdown_cancels(tmp_path: Path) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fetch(url: str) -> bytes:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("не дойдёт")

    geo = geo_module.GeoDatabase(tmp_path, fetch=fetch)
    async with IdentityHub(store=MemoryStore()) as hub:
        app = create_identity_api(hub=hub, auth=auth, geo=geo)
        async with asyncio.timeout(5):
            async with app.lifespan():
                await started.wait()
                assert geo.info().fetching
            assert cancelled.is_set()
    assert not geo.info().fetching
