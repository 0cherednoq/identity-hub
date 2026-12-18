"""Страна прокси по базе IP: проверка и запись берут страну из одного места, ручная не теряется."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.fixtures.mmdb import NETWORKS, build_mmdb

from identity_hub import ProxyCreate, SpaceHandle
from identity_hub.geo import CountryAssignment, GeoDatabase, assign_countries, with_countries

pytestmark = pytest.mark.conformance


async def test_assign_keeps_manual_country_after_database_update(space: SpaceHandle, tmp_path: Path) -> None:
    geo = GeoDatabase(tmp_path)
    await geo.install(build_mmdb())
    create = space.proxies.create
    plain = await create("http://8.8.8.8:80", group="g")
    manual = await create("http://5.1.1.1:80", group="g", country="FR")
    by_address = await create("http://5.2.2.2:80", group="g", country="NL", country_source="proxy_ip")
    by_exit = await create("http://5.3.3.3:80", group="g", country="NL", country_source="exit_ip")
    domain = await create("http://gate.example:80", group="g")
    private = await create("http://10.0.0.1:80", group="g")

    first = await assign_countries(space, geo, actor="geo", page_size=2)

    assert first == CountryAssignment(checked=4, updated=2, unknown=2)
    countries = {
        proxy.id: (proxy.country, proxy.country_source) for proxy in (await space.proxies.list()).items
    }
    assert countries == {
        plain.id: ("US", "proxy_ip"),
        manual.id: ("FR", "manual"),
        by_address.id: ("DE", "proxy_ip"),
        by_exit.id: ("NL", "exit_ip"),
        domain.id: (None, None),
        private.id: (None, None),
    }

    # Новая база: сеть 5.0.0.0/8 теперь в Польше.
    await geo.install(build_mmdb({**NETWORKS, "5.0.0.0/8": "PL"}))
    second = await assign_countries(space, geo, actor="geo")

    assert second == CountryAssignment(checked=4, updated=1, unknown=2)
    after = {proxy.id: (proxy.country, proxy.country_source) for proxy in (await space.proxies.list()).items}
    assert after == countries | {by_address.id: ("PL", "proxy_ip")}


async def test_check_and_import_take_country_from_same_place(space: SpaceHandle, tmp_path: Path) -> None:
    geo = GeoDatabase(tmp_path)
    await geo.install(build_mmdb())
    existing = await space.proxies.create("http://u:old@5.9.9.9:80", group="g", country="FR")
    items: list[str | ProxyCreate] = [
        "http://u:new@5.9.9.9:80",
        "socks5://user:pw@[2001:4860:4860::8888]:1080",
        "http://gate.example:80",
        ProxyCreate("http", "31.1.1.1", 80, country="IT"),
        "broken",
    ]

    check = await space.proxies.check(with_countries(items, geo), group="g")
    shown = [(item.match, item.country, item.country_source) for item in check.items]
    assert shown == [
        ("existing", "DE", "proxy_ip"),
        ("new", "US", "proxy_ip"),
        ("new", None, None),
        ("new", "IT", "manual"),
        ("error", None, None),
    ]

    written = await space.proxies.create_many(with_countries(items[:4], geo), group="g", on_existing="update")
    stored = {proxy.id: proxy for proxy in (await space.proxies.list()).items}
    for item, created in zip(check.items, written.items, strict=False):
        proxy = stored[created.id]
        if item.match == "new":
            assert (proxy.country, proxy.country_source) == (item.country, item.country_source)
    ipv6 = stored[written.items[1].id]
    assert ipv6.host == "2001:4860:4860::8888"
    assert await space.proxies.url(ipv6.id) == "socks5://user:pw@[2001:4860:4860::8888]:1080"
    # Ручная страна существующего прокси выше по точности, чем страна по адресу.
    assert (stored[existing.id].country, stored[existing.id].country_source) == ("FR", "manual")
