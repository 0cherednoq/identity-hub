"""HTTP-раздел базы стран в трёх способах подключения."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from tests.fixtures.mmdb import build_mmdb

from identity_hub import IdentityHub
from identity_hub.geo import GeoDatabase
from identity_hub.testing import MemoryStore
from identity_hub.web import Principal, create_identity_api

READ = {"x-user": "reader"}
WRITE = {"x-user": "writer"}
OWNER = {"x-user": "owner"}
SPACE = "/v1/spaces/main/geo"


def auth(request):
    user = request.headers.get("x-user")
    if user == "owner":
        return Principal("Владелец", frozenset({"read", "write"}))
    permissions = {"reader": {"read"}, "writer": {"read", "write"}}.get(user)
    if permissions is None:
        return None
    return Principal("Оператор", frozenset(permissions), frozenset({"main"}))


def geo_database(directory: Path, archive: bytes | None = None) -> GeoDatabase:
    async def fetch(url: str) -> bytes:
        if archive is None:
            raise OSError("нет сети")
        return archive

    return GeoDatabase(directory, fetch=fetch, clock=lambda: datetime(2026, 12, 18, tzinfo=UTC))


async def test_without_database_everything_works(api_client) -> None:
    async with IdentityHub(store=MemoryStore()) as hub:
        await hub.spaces.ensure("main", "Основное")
        async with api_client(create_identity_api(hub=hub, auth=auth)) as client:
            info = await client.get("v1/geo", headers=READ)
            assert info.status_code == 200
            assert info.json() | {"source": None} == {
                "configured": False,
                "available": False,
                "name": None,
                "built_at": None,
                "updated_at": None,
                "size": None,
                "stale": False,
                "fetching": False,
                "last_error": None,
                "last_attempt_at": None,
                "source": None,
            }
            assert info.json()["source"]["url"].startswith("https://db-ip.com/")
            assert info.json()["source"]["license"] == "CC BY 4.0"

            body = {"group": "g", "items": [{"url": "http://8.8.8.8:80"}]}
            check = await client.post(f"{SPACE[1:]}/proxies/check", headers=READ, json=body)
            assert check.status_code == 200, check.text
            assert check.json()["items"][0] | {"country": None, "match": "new"} == check.json()["items"][0]

            written = await client.post(f"{SPACE[1:]}/proxies/import", headers=WRITE, json=body)
            assert written.status_code == 200, written.text
            assert written.json()["created"] == 1
            (proxy,) = (await hub.space("main").proxies.list()).items
            assert proxy.country is None

            for path, headers in (("v1/geo/download", OWNER), (f"{SPACE[1:]}/assign", WRITE)):
                response = await client.post(path, headers=headers)
                assert response.status_code == 409, response.text
                assert response.json()["error"]["code"] == "operation_not_allowed"


async def test_upload_download_and_access(api_client, tmp_path: Path) -> None:
    archive = build_mmdb(compress=True)
    async with IdentityHub(store=MemoryStore()) as hub:
        # Автоскачивание выключено: здесь проверяется, что базы нет, пока её не загрузили.
        app = create_identity_api(
            hub=hub, auth=auth, geo=geo_database(tmp_path, archive), geo_auto_fetch=False
        )
        async with api_client(app) as client:
            info = await client.get("v1/geo", headers=READ)
            assert info.json()["configured"] and not info.json()["available"]

            upload = "v1/geo/upload"
            files = {"file": ("country.mmdb", build_mmdb(), "application/octet-stream")}
            for headers, status in (({}, 401), (READ, 403), (WRITE, 403)):
                response = await client.post(upload, headers=headers, files=files)
                assert response.status_code == status, response.text
                response = await client.post("v1/geo/download", headers=headers)
                assert response.status_code == status, response.text

            response = await client.post(upload, headers=OWNER, files=files)
            assert response.status_code == 200, response.text
            uploaded = response.json()
            assert uploaded["available"] and uploaded["name"] == "DBIP-Country-Lite"
            assert uploaded["size"] == len(files["file"][1])

            broken = {"file": ("country.mmdb", b"", "application/octet-stream")}
            response = await client.post(upload, headers=OWNER, files=broken)
            assert response.status_code == 422, response.text
            assert (await client.get("v1/geo", headers=READ)).json() == uploaded

            response = await client.post("v1/geo/download", headers=OWNER)
            assert response.status_code == 200, response.text
            assert response.json()["available"]

            schema = (await client.get("schema/openapi.json")).json()
            assert "https://db-ip.com" in schema["paths"]["/v1/geo"]["get"]["description"]


async def test_download_failure_keeps_file(api_client, tmp_path: Path) -> None:
    async with IdentityHub(store=MemoryStore()) as hub:
        geo = geo_database(tmp_path)
        await geo.install(build_mmdb())
        async with api_client(create_identity_api(hub=hub, auth=auth, geo=geo)) as client:
            response = await client.post("v1/geo/download", headers=OWNER)
            assert response.status_code == 502, response.text
            assert response.json()["error"]["code"] == "geo_download_failed"
            assert (await client.get("v1/geo", headers=READ)).json()["available"]


async def test_check_import_and_assign(api_client, tmp_path: Path) -> None:
    async with IdentityHub(store=MemoryStore()) as hub:
        space = await hub.spaces.ensure("main", "Основное")
        manual = await space.proxies.create("http://5.9.9.9:80", group="g", country="FR")
        plain = await space.proxies.create("http://5.8.8.8:80", group="g")
        geo = geo_database(tmp_path)
        await geo.install(build_mmdb())
        async with api_client(create_identity_api(hub=hub, auth=auth, geo=str(tmp_path))) as client:
            body = {
                "group": "g",
                "items": [
                    {"url": "http://u:p@31.1.1.1:80"},
                    {"url": "http://5.9.9.9:80"},
                    {"url": "socks5://[2001:4860:4860::8888]:1080", "country": "IT"},
                    {"url": "http://gate.example:80", "kind": "mobile"},
                    {"url": "broken"},
                ],
            }
            check = await client.post(f"{SPACE[1:]}/proxies/check", headers=READ, json=body)
            assert check.status_code == 200, check.text
            shown = [
                (item["match"], item["country"], item["country_source"]) for item in check.json()["items"]
            ]
            assert shown == [
                ("new", "PL", "proxy_ip"),
                ("existing", "DE", "proxy_ip"),
                ("new", "IT", "manual"),
                ("new", None, None),
                ("error", None, None),
            ]

            body["items"] = body["items"][:4]
            written = await client.post(f"{SPACE[1:]}/proxies/import", headers=WRITE, json=body)
            assert written.status_code == 200, written.text
            assert (written.json()["created"], written.json()["updated"]) == (3, 0)
            stored = {proxy.host: proxy for proxy in (await space.proxies.list()).items}
            assert (stored["31.1.1.1"].country, stored["31.1.1.1"].country_source) == ("PL", "proxy_ip")
            assert (stored["2001:4860:4860::8888"].country, stored["gate.example"].kind) == ("IT", "mobile")
            assert (stored["5.9.9.9"].country, stored["5.9.9.9"].country_source) == ("FR", "manual")

            for path, headers, status in (
                (f"{SPACE[1:]}/assign", {}, 401),
                (f"{SPACE[1:]}/assign", READ, 403),
                ("v1/spaces/other/geo/assign", WRITE, 403),
                (f"{SPACE[1:]}/proxies/import", READ, 403),
                ("v1/spaces/other/geo/proxies/check", READ, 403),
            ):
                response = await client.post(path, headers=headers, json=body)
                assert response.status_code == status, response.text

            response = await client.post(f"{SPACE[1:]}/assign", headers=WRITE)
            assert response.status_code == 200, response.text
            assert response.json() == {"checked": 3, "updated": 1, "unknown": 1}
            assert (await space.proxies.get(plain.id)).country == "DE"
            assert (await space.proxies.get(manual.id)).country == "FR"


async def test_missing_space_and_invalid_body(api_client, tmp_path: Path) -> None:
    async with IdentityHub(store=MemoryStore()) as hub:
        app = create_identity_api(
            hub=hub, auth=lambda request: Principal("all", frozenset({"read", "write"}))
        )
        async with api_client(app) as client:
            body = {"group": "g", "items": [{"url": "http://8.8.8.8:80"}]}
            response = await client.post("v1/spaces/missing/geo/proxies/check", json=body)
            assert response.status_code == 404, response.text
            response = await client.post("v1/spaces/missing/geo/proxies/check", json={"items": 1})
            assert response.status_code == 422, response.text


def test_geo_section_can_be_excluded() -> None:
    app = create_identity_api(hub=IdentityHub(store=MemoryStore()), auth=auth, exclude=["geo"])
    assert not any(path.startswith("/v1/geo") for path in app.openapi_schema.paths or {})
