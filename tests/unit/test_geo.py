"""База стран: определение без сети, замена файла, скачивание через подменённую загрузку."""

from __future__ import annotations

import gzip
import os
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from identity_hub import ProxyCreate, ValidationFailed
from identity_hub.geo import (
    DBIP_URL,
    GeoDatabase,
    GeoDownloadFailed,
    GeoInfo,
    proxy_countries,
    with_countries,
)
from tests.fixtures.mmdb import build_mmdb

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 18, 12, tzinfo=UTC)


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = socket.socket.connect

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("сеть в определении страны не используется")

    def local_only(sock: socket.socket, address: object) -> None:
        # Цикл asyncio в Windows соединяет пару сокетов через 127.0.0.1.
        if not (isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1")):
            refuse()
        connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", local_only)


def database(directory: Path, fetch=None) -> GeoDatabase:
    return GeoDatabase(directory, fetch=fetch, clock=lambda: NOW)


async def test_ten_thousand_addresses_without_network(tmp_path: Path, no_network: None) -> None:
    geo = database(tmp_path)
    await geo.install(build_mmdb())
    addresses = [
        f"5.{i // 256}.{i % 256}.7" if i % 2 else f"31.{i // 256}.{i % 256}.9" for i in range(10_000)
    ]

    found = geo.countries(addresses)

    assert found == ["DE" if i % 2 else "PL" for i in range(10_000)]
    items = [f"socks5://user:pw@{address}:1080" for address in addresses]
    countries = proxy_countries(items, geo)
    assert countries == [(code, "proxy_ip") for code in found]


@pytest.mark.parametrize(
    ("address", "country"),
    [
        ("8.8.8.8", "US"),
        ("2001:4860:4860::8888", "US"),
        ("[2a02:6b8::1]", "DE"),
        ("::ffff:8.8.8.8", "US"),
        ("10.0.0.1", None),
        ("192.168.1.1", None),
        ("127.0.0.1", None),
        ("100.64.0.1", None),
        ("169.254.1.1", None),
        ("::1", None),
        ("fe80::1", None),
        ("fd00::1", None),
        ("224.0.0.1", None),
        ("gate.example", None),
        ("", None),
        ("203.0.113.5", None),
        ("77.88.8.8", None),
    ],
)
async def test_country_of_address(tmp_path: Path, address: str, country: str | None) -> None:
    geo = database(tmp_path)
    await geo.install(build_mmdb())
    assert geo.country(address) == country


async def test_without_database_country_is_unknown(tmp_path: Path) -> None:
    geo = database(tmp_path / "missing")

    assert geo.info() == GeoInfo(False)
    assert geo.country("8.8.8.8") is None
    items: list[str | ProxyCreate] = ["http://8.8.8.8:80", "broken"]
    assert with_countries(items, geo) == items
    assert proxy_countries(items, None) == [(None, None), (None, None)]


async def test_info_and_stale_warning(tmp_path: Path) -> None:
    geo = database(tmp_path)
    data = build_mmdb(built_at=NOW - timedelta(days=10))
    info = await geo.install(data)

    assert (info.available, info.name, info.size, info.stale) == (True, "DBIP-Country-Lite", len(data), False)
    assert info.built_at == (NOW - timedelta(days=10)).replace(microsecond=0)
    assert geo.info() == info

    stale = await geo.install(build_mmdb(built_at=NOW - timedelta(days=61)))
    assert stale.stale and geo.info().stale


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "пуст"),
        (b"not a database", "не файл MMDB"),
        (b"\x1f\x8b broken gzip", "gzip"),
        (gzip.compress(b"not a database"), "не файл MMDB"),
        ("cities", "известных адресов"),
        ("partial", "известных адресов"),
    ],
)
async def test_broken_file_keeps_working_database(tmp_path: Path, content: bytes | str, message: str) -> None:
    geo = database(tmp_path)
    before = await geo.install(build_mmdb())
    if content == "cities":
        content = build_mmdb({network: {"city": "Berlin"} for network in ("8.8.8.0/24", "1.1.1.0/24")})
    elif content == "partial":
        content = build_mmdb({"8.8.8.0/24": "US"})
    assert isinstance(content, bytes)

    with pytest.raises(ValidationFailed, match=message):
        await geo.install(content)

    assert geo.info() == before
    assert geo.country("8.8.8.8") == "US"
    assert sorted(os.listdir(tmp_path)) == ["country.mmdb"]


async def test_gzip_upload_and_ipv4_database(tmp_path: Path) -> None:
    geo = database(tmp_path)
    networks = {"8.8.8.0/24": "US", "1.1.1.0/24": "AU", "9.9.9.0/24": "CH", "5.0.0.0/8": "DE"}
    await geo.install(build_mmdb(networks, ip_version=4, compress=True))

    assert geo.country("5.1.2.3") == "DE"
    assert geo.country("2001:4860:4860::8888") is None


async def test_replaced_file_is_picked_up_without_restart(tmp_path: Path) -> None:
    geo = database(tmp_path)
    await geo.install(build_mmdb())
    assert geo.country("5.1.1.1") == "DE"

    # Файл положили вручную, например на сервере без интернета.
    candidate = tmp_path / "manual.mmdb"
    candidate.write_bytes(
        build_mmdb({**dict.fromkeys(("8.8.8.0/24", "1.1.1.0/24"), "US"), "5.0.0.0/8": "FR"})
    )
    os.replace(candidate, geo.path)
    assert geo.country("5.1.1.1") == "FR"
    assert geo.info().available

    geo.path.write_bytes(b"broken by hand")
    assert geo.country("5.1.1.1") is None
    assert not geo.info().available

    geo.path.unlink()
    assert geo.info() == GeoInfo(False)


async def test_download_takes_current_or_previous_month(tmp_path: Path) -> None:
    requested: list[str] = []
    archive = build_mmdb(compress=True)

    async def fetch(url: str) -> bytes:
        requested.append(url)
        if "2026-12" in url:
            raise OSError("404")
        return archive

    geo = database(tmp_path, fetch)
    info = await geo.download()

    assert requested == [DBIP_URL.format(month="2026-12"), DBIP_URL.format(month="2026-11")]
    assert info.available and geo.country("8.8.8.8") == "US"


@pytest.mark.parametrize("answer", [b"", b"<html>maintenance</html>", "offline"])
async def test_failed_download_keeps_previous_file(tmp_path: Path, answer: bytes | str) -> None:
    async def fetch(url: str) -> bytes:
        if isinstance(answer, str):
            raise OSError(answer)
        return answer

    geo = database(tmp_path, fetch)
    before = await geo.install(build_mmdb())
    with pytest.raises(GeoDownloadFailed):
        await geo.download()

    assert geo.info() == before
    assert geo.country("8.8.8.8") == "US"
    assert sorted(os.listdir(tmp_path)) == ["country.mmdb"]


async def test_with_countries_keeps_given_country(tmp_path: Path) -> None:
    geo = database(tmp_path)
    await geo.install(build_mmdb())
    manual = ProxyCreate("http", "5.1.1.1", 80, country="FR")
    exit_country = ProxyCreate("http", "5.1.1.2", 80, country="NL", country_source="exit_ip")
    typed = ProxyCreate("http", "5.1.1.3", 80, kind="mobile")

    items = with_countries(
        ["http://u:p@5.1.1.4:80", "http://gate.example:80", "broken", manual, exit_country, typed], geo
    )

    assert items[0] == ProxyCreate("http", "5.1.1.4", 80, "u", "p", country="DE", country_source="proxy_ip")
    assert items[1:5] == ["http://gate.example:80", "broken", manual, exit_country]
    assert items[5] == ProxyCreate(
        "http", "5.1.1.3", 80, kind="mobile", country="DE", country_source="proxy_ip"
    )
    assert proxy_countries([manual, exit_country], geo) == [("FR", "manual"), ("NL", "exit_ip")]
