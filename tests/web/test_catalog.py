"""HTTP-контракт каталога, в том числе для динамических сервисов."""

from typing import Annotated

import pytest
from pydantic import BaseModel, SecretStr
from tests._backends import selected_backends
from tests.fixtures.services import FAKE_TG

from identity_hub import (
    DataField,
    IdentityCreate,
    IdentityHub,
    RuntimeServiceCreate,
    RuntimeServiceDefinition,
    Service,
)
from identity_hub.testing import MemoryStore
from identity_hub.web import Principal, create_identity_api

CATALOG_URLS = (
    "/v1/spaces",
    "/v1/spaces/visible/services",
    "/v1/spaces/visible/services/fake_tg",
    "/v1/spaces/visible/services/fake_tg/fields",
)
CATALOG_PATHS = {
    "/v1/spaces",
    "/v1/spaces/{space}/services",
    "/v1/spaces/{space}/services/{service}",
    "/v1/spaces/{space}/services/{service}/fields",
}

ADDED_PATHS = {
    "leases": {
        "/v1/spaces/{space}/leases",
        "/v1/spaces/{space}/leases/history",
        "/v1/spaces/{space}/leases/{lease_id}/revoke",
        "/v1/spaces/{space}/leases/accounts/{id}/revoke",
        "/v1/spaces/{space}/leases/{lease_id}/logs",
    },
    "events": {
        "/v1/spaces/{space}/events",
        "/v1/spaces/{space}/events/{id}",
    },
    "notifications": {
        "/v1/spaces/{space}/notifications/channels",
        "/v1/spaces/{space}/notifications/channels/{id}",
        "/v1/spaces/{space}/notifications/channels/{id}/enabled",
        "/v1/spaces/{space}/notifications/channels/{id}/test",
        "/v1/spaces/{space}/notifications/rules",
        "/v1/spaces/{space}/notifications/rules/{id}",
        "/v1/spaces/{space}/notifications/deliveries",
        "/v1/spaces/{space}/notifications/deliveries/{id}/retry",
    },
    "webhooks": {
        "/v1/spaces/{space}/webhooks/endpoints",
        "/v1/spaces/{space}/webhooks/endpoints/{id}",
        "/v1/spaces/{space}/webhooks/endpoints/{id}/enabled",
        "/v1/spaces/{space}/webhooks/endpoints/{id}/test",
        "/v1/spaces/{space}/webhooks/endpoints/{id}/rotate-secret",
        "/v1/spaces/{space}/webhooks/deliveries",
        "/v1/spaces/{space}/webhooks/deliveries/{id}/retry",
    },
    "overview": {
        "/v1/spaces/{space}/overview",
        "/v1/spaces/{space}/overview/pool-capacity",
        "/v1/spaces/matrix",
        "/v1/spaces/create",
        "/v1/background",
        "/v1/spaces/{space}/overview/pools",
        "/v1/spaces/{space}",
    },
    "analytics": {
        "/v1/spaces/{space}/analytics/series",
        "/v1/spaces/{space}/analytics/funnel",
        "/v1/spaces/{space}/analytics/time-to",
        "/v1/spaces/{space}/analytics/cohorts",
        "/v1/spaces/{space}/analytics/ban-rate",
        "/v1/spaces/{space}/analytics/utilization",
        "/v1/spaces/{space}/analytics/proxy-quality",
    },
    "geo": {
        "/v1/geo",
        "/v1/geo/download",
        "/v1/geo/upload",
        "/v1/spaces/{space}/geo/assign",
        "/v1/spaces/{space}/geo/proxies/check",
        "/v1/spaces/{space}/geo/proxies/import",
    },
    "proxies": {
        "/v1/spaces/{space}/proxies",
        "/v1/spaces/{space}/proxies/{id}",
        "/v1/spaces/{space}/proxies/{id}/enabled",
        "/v1/spaces/{space}/proxies/{id}/status",
        "/v1/spaces/{space}/proxies/groups",
        "/v1/spaces/{space}/proxies/groups/{name}",
        "/v1/spaces/{space}/proxies/check",
        "/v1/spaces/{space}/proxies/import",
        "/v1/spaces/{space}/proxies/delete-down",
        "/v1/spaces/{space}/services/{service}/proxy-rules",
        "/v1/spaces/{space}/services/{service}/proxies/replace-down",
        "/v1/spaces/{space}/proxies/bulk",
        "/v1/spaces/{space}/proxies/{id}/move",
        "/v1/spaces/{space}/proxies/{id}/accounts",
        "/v1/spaces/{space}/proxies/groups/{name}/check",
        "/v1/spaces/{space}/proxies/groups/{name}/places",
    },
    "fields": {
        "/v1/spaces/{space}/services/{service}/accounts/aggregate",
        "/v1/spaces/{space}/accounts/{id}/fields/{key}/history",
        "/v1/spaces/{space}/services/{service}/fields/{key}/series",
        "/v1/spaces/{space}/fields/rebuild-hours",
    },
    "views": {"/v1/services/{service}/view"},
}


@pytest.mark.parametrize(
    ("options", "enabled"),
    [
        ({}, True),
        ({"include": {"catalog"}}, True),
        ({"include": set()}, False),
        ({"exclude": {"catalog"}}, False),
        ({"exclude": set()}, True),
        ({"exclude": {"imports"}}, True),
        ({"exclude": set(ADDED_PATHS)}, True),
        ({"include": {"imports"}}, False),
    ],
)
async def test_catalog_sections(api_client, options, enabled):
    async with IdentityHub(store=MemoryStore(), services=[FAKE_TG]) as hub:
        await hub.spaces.ensure("visible")
        app = create_identity_api(hub=hub, auth=lambda request: Principal("Оператор"), **options)
        async with api_client(app) as client:
            assert (await client.get("/v1/me")).status_code == 200
            for url in CATALOG_URLS:
                response = await client.get(url)
                assert response.status_code == (200 if enabled else 404)
                if not enabled:
                    assert response.json() == {
                        "error": {"code": "not_found", "message": "Ручка не найдена", "details": []}
                    }
            schema = (await client.get("/schema")).json()

    account_paths = (
        {
            "/v1/spaces/{space}/services/{service}/view-options",
            "/v1/spaces/{space}/accounts/query",
            "/v1/spaces/{space}/accounts/facets",
            "/v1/spaces/{space}/accounts/{id}",
            "/v1/spaces/{space}/accounts/{id}/commands",
            "/v1/spaces/{space}/accounts/bulk",
        }
        if "include" not in options
        else set()
    )
    import_paths = (
        {
            "/v1/spaces/{space}/services/{service}/sources",
            "/v1/spaces/{space}/services/{service}/sources/{index}/read",
            "/v1/spaces/{space}/imports/check",
            "/v1/spaces/{space}/imports/run",
            "/v1/spaces/{space}/imports/stage",
            "/v1/spaces/{space}/imports/runs",
            "/v1/spaces/{space}/imports/runs/{id}",
            "/v1/spaces/{space}/imports/runs/{id}/cancel",
        }
        if ("include" not in options or "imports" in options["include"])
        and "imports" not in options.get("exclude", set())
        else set()
    )
    expected = {"/v1/me"} | account_paths | import_paths | (CATALOG_PATHS if enabled else set())
    for section in options.get("include", ADDED_PATHS):
        if section in ADDED_PATHS and section not in options.get("exclude", set()):
            expected.update(ADDED_PATHS[section])
    assert set(schema["paths"]) == expected
    if enabled:
        models = schema["components"]["schemas"]
        assert set(models["SpaceResponse"]["properties"]) == {"id", "slug", "title", "timezone"}
        assert set(models["ServiceResponse"]["properties"]) == {
            "name",
            "title",
            "url",
            "total",
            "spaces",
            "fields",
            "schemas",
            "operations",
            "verifications",
            "tiers",
            "standing_codes",
            "proxy_policy",
            "capabilities",
        }
        assert set(models["CatalogFieldResponse"]["properties"]) == {
            "key",
            "source",
            "namespace",
            "path",
            "kind",
            "title",
            "unit",
            "description",
            "choices",
            "filterable",
            "sortable",
            "aggregate",
            "history",
        }
        assert all(schema["paths"][path]["get"]["tags"] == ["catalog"] for path in CATALOG_PATHS)


async def test_catalog_permissions_and_space_scope(api_client):
    def auth(request):
        return {
            "restricted": Principal("Оператор", spaces=frozenset({"visible", "missing"})),
            "all": Principal("Оператор"),
            "empty": Principal("Оператор", spaces=frozenset()),
            "asterisk": Principal("Оператор", spaces=frozenset({"*"})),
            "writer": Principal("Оператор", permissions=frozenset({"write"})),
        }.get(request.headers.get("x-user"))

    async with IdentityHub(store=MemoryStore(), services=[FAKE_TG]) as hub:
        visible = await hub.spaces.ensure("visible", "Доступное")
        await hub.spaces.ensure("hidden")
        star = await hub.spaces.ensure("*")
        await visible.identities.create(
            IdentityCreate(service="fake_tg", external_ref="visible"), actor="test"
        )
        await star.identities.create(IdentityCreate(service="fake_tg", external_ref="star"), actor="test")
        app = create_identity_api(hub=hub, auth=auth)
        async with api_client(app) as client:
            for url in CATALOG_URLS:
                denied = await client.get(url)
                assert denied.status_code == 401
                forbidden = await client.get(url, headers={"x-user": "writer"})
                assert forbidden.status_code == 403

            for user, slugs in [
                ("restricted", ["visible"]),
                ("all", ["*", "hidden", "visible"]),
                ("empty", []),
                ("asterisk", ["*"]),
            ]:
                response = await client.get("/v1/spaces", headers={"x-user": user})
                assert response.status_code == 200
                assert [item["slug"] for item in response.json()] == slugs
                if user == "restricted":
                    assert response.json() == [
                        {
                            "id": str((await visible.ref()).id),
                            "slug": "visible",
                            "title": "Доступное",
                            "timezone": "UTC",
                        }
                    ]

            response = await client.get("/v1/spaces/*/services/fake_tg", headers={"x-user": "asterisk"})
            assert response.status_code == 200
            assert response.json()["total"] == 1
            assert response.json()["spaces"] == [{"space_slug": "*", "count": 1}]

            for url in CATALOG_URLS[1:]:
                for slug, status, code in [
                    ("hidden", 403, "forbidden"),
                    ("outside-scope", 403, "forbidden"),
                    ("missing", 404, "not_found"),
                    ("visible", 200, None),
                ]:
                    response = await client.get(
                        url.replace("/visible/", f"/{slug}/"), headers={"x-user": "restricted"}
                    )
                    assert response.status_code == status
                    if code is not None:
                        assert response.json()["error"]["code"] == code

            for url in CATALOG_URLS[2:]:
                response = await client.get(
                    url.replace("fake_tg", "missing"), headers={"x-user": "restricted"}
                )
                assert response.status_code == 404
                assert response.json()["error"]["code"] == "not_found"


class Wallet(BaseModel):
    coins: Annotated[int, DataField("Монеты", unit="шт.", aggregate={"sum", "count"}, history=True)]
    private_key: SecretStr


class Config(BaseModel):
    pass


class WalletTemplate:
    name = "wallet/v1"
    config_schema = Config

    def build(self, definition: RuntimeServiceDefinition) -> Service:
        return Service(
            name=definition.name, title=definition.title, url=definition.url, data={"wallet": Wallet}
        )


@pytest.fixture(
    params=[
        pytest.param(backend, marks=pytest.mark.pg) if backend == "postgres" else backend
        for backend in selected_backends()
    ]
)
def backend(request):
    """Оба хаба используют одно хранилище, но каждый имеет свой кэш сервисов."""
    if request.param == "postgres":
        return {"sessionmaker": request.getfixturevalue("sessionmaker")}
    return {"store": MemoryStore()}


async def test_runtime_catalog_uses_durable_definitions(api_client, backend):
    async with (
        IdentityHub(**backend, services=[FAKE_TG], service_templates=[WalletTemplate()]) as reader,
        IdentityHub(**backend, services=[FAKE_TG], service_templates=[WalletTemplate()]) as writer,
    ):
        visible = await writer.spaces.ensure("visible")
        hidden = await writer.spaces.ensure("hidden")
        app = create_identity_api(
            hub=reader, auth=lambda request: Principal("Оператор", spaces=frozenset({"visible"}))
        )
        async with api_client(app) as client:
            response = await client.get("/v1/spaces/visible/services")
            assert response.status_code == 200
            assert [item["name"] for item in response.json()] == ["fake_tg"]

            definition = await writer.service_definitions.create(
                RuntimeServiceCreate(name="farm", title="Ферма", url=None, template=WalletTemplate.name),
                actor="test",
            )
            for space in (visible, hidden):
                await space.identities.create(
                    IdentityCreate(service="farm", external_ref=space.slug), actor="test"
                )
            response = await client.get("/v1/spaces/visible/services")
            assert response.status_code == 200
            telegram, farm = response.json()
            assert (farm["name"], farm["title"], farm["total"]) == ("farm", "Ферма", 1)
            assert farm["spaces"] == [{"space_slug": "visible", "count": 1}]
            assert telegram["name"] == "fake_tg"
            read_channel = next(item for item in telegram["operations"] if item["kind"] == "read_channel")
            assert read_channel["quotas"][0]["limit"] == 100
            assert (await client.get("/v1/spaces/visible/services/farm")).json() == farm

            response = await client.get("/v1/spaces/visible/services/farm/fields")
            assert response.status_code == 200
            assert response.json() == farm["fields"]
            fields = {field["key"]: field for field in response.json()}
            assert fields["data.wallet.coins"] == {
                "key": "data.wallet.coins",
                "source": "data",
                "namespace": "wallet",
                "path": ["coins"],
                "kind": "integer",
                "title": "Монеты",
                "unit": "шт.",
                "description": None,
                "choices": [],
                "filterable": True,
                "sortable": True,
                "aggregate": ["count", "sum"],
                "history": True,
            }
            assert "data.wallet.private_key" not in fields

            updated = await writer.service_definitions.update(
                "farm", title="Ферма 2", expected_revision=definition.revision, actor="test"
            )
            response = await client.get("/v1/spaces/visible/services/farm")
            assert response.status_code == 200
            assert response.json()["title"] == "Ферма 2"
            await writer.service_definitions.disable("farm", expected_revision=updated.revision, actor="test")
            response = await client.get("/v1/spaces/visible/services")
            assert response.status_code == 200
            assert [item["name"] for item in response.json()] == ["fake_tg"]
            for suffix in ("", "/fields"):
                response = await client.get(f"/v1/spaces/visible/services/farm{suffix}")
                assert response.status_code == 409
                assert response.json()["error"]["code"] == "operation_not_allowed"
