"""HTTP-контракт списка аккаунтов."""

from pydantic import BaseModel

from identity_hub import IdentityCreate, IdentityHub, ProxyPolicy, Service
from identity_hub.testing import MemoryStore
from identity_hub.web import Principal, create_identity_api


class Profile(BaseModel):
    score: int


class Attributes(BaseModel):
    group: str


class Credentials(BaseModel):
    login: str
    password: str
    extra: str


class Session(BaseModel):
    token: str


SERVICE = Service(
    name="farm",
    title="Ферма",
    profile=Profile,
    attributes=Attributes,
    data={"extra": Attributes},
    filterable_profile={"score"},
    credentials=Credentials,
    session=Session,
    login_field="login",
    password_field="password",
)
PATH = "/v1/spaces/main"


def auth(request):
    return {
        "reader": Principal("Читатель", spaces=frozenset({"main", "missing"})),
        "writer": Principal("Оператор", permissions=frozenset({"write"})),
    }.get(request.headers.get("x-user"))


async def test_account_projection_and_counts(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[SERVICE]) as hub:
        space = await hub.spaces.ensure("main")
        await space.identities.create_many(
            [
                IdentityCreate(
                    service=SERVICE,
                    external_ref=f"farm-{index:02}",
                    profile={"score": index},
                    attributes={"group": "A"},
                    lifecycle="ready" if index < 88 else "retired",
                )
                for index in range(89)
            ],
            actor="тест",
        )
        identity = await space.identities.get_by_ref("farm", "farm-87")
        await space.secrets.replace_credentials(
            identity.id,
            {"login": "worker", "password": "example", "extra": "hidden"},
            actor="тест",
        )
        await space.secrets.replace_session(identity.id, {"token": "hidden-session"}, actor="тест")
        app = create_identity_api(hub=hub, auth=auth, include={"accounts"})
        async with api_client(app) as client:
            client.headers["x-user"] = "reader"
            response = await client.get(f"{PATH}/services/farm/view-options")
            assert response.status_code == 200, response.text
            view = response.json()
            columns = {column["key"]: column for column in view["columns"]}
            assert columns["profile.score"]["sortable"] and columns["profile.score"]["filterable"]
            assert not columns["attributes.group"]["sortable"]
            assert "data.extra.group" not in columns
            assert "proxy" not in view["defaults"]["blocks"]
            assert "proxy_country" not in view["defaults"]["blocks"]
            assert all(block["key"] != "proxy_country" for block in view["blocks"])
            assert "credential_unverified" not in view["defaults"]["blocks"]
            assert {block["key"]: block["has_counts"] for block in view["blocks"]}["lifecycle"]

            common = {"service": "farm", "q": "farm-", "filters": {"lifecycle": ["ready"]}}
            response = await client.post(f"{PATH}/accounts/facets", json={**common, "blocks": ["lifecycle"]})
            assert response.status_code == 200, response.text
            counts = response.json()
            assert counts["total"] == counts["blocks"]["lifecycle"]["ready"] == 88
            response = await client.post(
                f"{PATH}/accounts/query", json={**common, "columns": [], "limit": 100}
            )
            assert response.status_code == 200, response.text
            assert len(response.json()["rows"]) == counts["blocks"]["lifecycle"]["ready"]

            query = {
                **common,
                "columns": ["profile.score", "attributes.group", "access"],
                "sort": "profile.score",
                "desc": True,
                "limit": 1,
            }
            response = await client.post(f"{PATH}/accounts/query", json=query)
            assert response.status_code == 200, response.text
            first = response.json()
            assert first["total"] == counts["total"]
            (row,) = first["rows"]
            assert set(row) == {"id", "revision", "profile.score", "attributes.group", "access"}
            assert row["id"] == str(identity.id)
            assert row["revision"] == (await space.identities.get(identity.id)).revision
            assert row["profile.score"] == 87
            assert row["attributes.group"] == "A"
            assert row["access"]["login"] == "worker"
            assert row["access"]["password"] == "example"
            assert row["access"]["credential_count"] == 1
            assert row["access"]["sessions"][0]["slot"] == "default"
            assert "hidden" not in response.text

            response = await client.post(
                f"{PATH}/accounts/query",
                json={
                    **query,
                    "cursor": first["next_cursor"],
                    "count": False,
                },
            )
            assert response.status_code == 200, response.text
            assert response.json()["rows"][0]["profile.score"] == 86
            assert response.json()["total"] is None

            response = await client.post(
                f"{PATH}/accounts/query",
                json={
                    **common,
                    "filters": {"profile.score": 87},
                    "columns": [],
                },
            )
            assert response.status_code == 200, response.text
            assert response.json()["rows"] == [{"id": row["id"], "revision": row["revision"]}]


async def test_proxy_country_filter_and_counts(api_client, account_backend):
    service = Service(name="with_proxy", title="Прокси", proxy_policy=ProxyPolicy(group="res"))
    async with IdentityHub(**account_backend, services=[service]) as hub:
        space = await hub.spaces.ensure("main")
        proxy = await space.proxies.create("http://10.0.0.1:80", group="res", country="DE")
        assigned = await space.identities.create(
            IdentityCreate(service=service, external_ref="de"), actor="тест"
        )
        await space.identities.create(IdentityCreate(service=service, external_ref="none"), actor="тест")
        async with space._tx() as tx:
            await tx.bind_proxy(assigned.id, proxy.id, None)
        app = create_identity_api(hub=hub, auth=auth, include={"accounts"})
        async with api_client(app) as client:
            client.headers["x-user"] = "reader"
            response = await client.get(f"{PATH}/services/with_proxy/view-options")
            assert response.status_code == 200, response.text
            view = response.json()
            assert {"key": "proxy_country", "has_counts": True} in view["blocks"]
            assert "proxy_country" in view["defaults"]["blocks"]

            conditions = {"service": service.name, "filters": {"proxy_country": ["DE", "PL"]}}
            response = await client.post(f"{PATH}/accounts/query", json={**conditions, "columns": []})
            assert response.status_code == 200, response.text
            assert response.json()["total"] == 1
            assert [row["id"] for row in response.json()["rows"]] == [str(assigned.id)]
            response = await client.post(
                f"{PATH}/accounts/facets", json={**conditions, "blocks": ["proxy_country"]}
            )
            assert response.status_code == 200, response.text
            assert response.json() == {
                "total": 1,
                "blocks": {"proxy_country": {"DE": 1, "PL": 0, "none": 1}},
                "timed_out": False,
            }

            for endpoint in ("query", "facets"):
                response = await client.post(
                    f"{PATH}/accounts/{endpoint}", json={"filters": {"proxy_country": ["de"]}}
                )
                assert response.status_code == 422, response.text


async def test_account_status_column_filter_counts_and_card(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[SERVICE]) as hub:
        space = await hub.spaces.ensure("main")
        await space.identities.create_many(
            [
                IdentityCreate(
                    service=SERVICE,
                    external_ref=ref,
                    lifecycle=lifecycle,
                    profile={"score": 1},
                    attributes={"group": "A"},
                )
                for ref, lifecycle in (("new", "ready"), ("old", "retired"))
            ],
            actor="тест",
        )
        retired = await space.identities.get_by_ref("farm", "old")
        app = create_identity_api(hub=hub, auth=auth, include={"accounts"})
        async with api_client(app) as client:
            client.headers["x-user"] = "reader"
            view = (await client.get(f"{PATH}/services/farm/view-options")).json()
            columns = {column["key"]: column for column in view["columns"]}
            assert columns["account_status"]["kind"] == "enum" and columns["account_status"]["filterable"]
            assert {"key": "account_status", "has_counts": True} in view["blocks"]

            conditions = {"service": "farm", "filters": {"account_status": ["retired"]}}
            response = await client.post(
                f"{PATH}/accounts/query", json={**conditions, "columns": ["account_status"]}
            )
            assert response.status_code == 200, response.text
            assert response.json()["rows"] == [
                {"id": str(retired.id), "revision": retired.revision, "account_status": "retired"}
            ]
            response = await client.post(
                f"{PATH}/accounts/facets", json={**conditions, "blocks": ["account_status"]}
            )
            assert response.status_code == 200, response.text
            assert response.json()["blocks"]["account_status"] == {
                "working": 0,
                "needs_login": 1,
                "paused": 0,
                "banned": 0,
                "retired": 1,
            }
            response = await client.get(f"{PATH}/accounts/{retired.id}")
            assert response.status_code == 200, response.text
            assert response.json()["account_status"] == "retired"
            response = await client.post(
                f"{PATH}/accounts/query", json={"filters": {"account_status": ["ready"]}}
            )
            assert response.status_code == 422, response.text


async def test_account_list_permissions_and_invalid_input(api_client):
    async with IdentityHub(store=MemoryStore(), services=[SERVICE]) as hub:
        await hub.spaces.ensure("main")
        await hub.spaces.ensure("hidden")
        async with api_client(create_identity_api(hub=hub, auth=auth)) as client:
            for method, suffix in [
                ("GET", "/services/farm/view-options"),
                ("POST", "/accounts/query"),
                ("POST", "/accounts/facets"),
            ]:
                payload = {"json": {}} if method == "POST" else {}
                assert (await client.request(method, PATH + suffix, **payload)).status_code == 401
                for user, slug, status in [
                    ("writer", "main", 403),
                    ("reader", "hidden", 403),
                    ("reader", "missing", 404),
                ]:
                    response = await client.request(
                        method,
                        f"/v1/spaces/{slug}{suffix}",
                        headers={"x-user": user},
                        **payload,
                    )
                    assert response.status_code == status, response.text

            client.headers["x-user"] = "reader"
            assert (await client.get(f"{PATH}/services/missing/view-options")).status_code == 404
            for suffix, body in [
                ("query", {"columns": ["data.extra.group"]}),
                ("query", {"filters": {"missing": True}}),
                ("query", {"filters": {"profile.missing": True}}),
                ("query", {"filters": {"auth": ["wrong"]}}),
                ("query", {"filters": {"created_from": "2026-01-01"}}),
                ("query", {"limit": 501}),
                ("query", {"cursor": "wrong"}),
                ("query", {"sort": "attributes.group"}),
                ("facets", {"blocks": ["attention"]}),
                ("facets", {"timeout": 0}),
                ("facets", {"filters": {"missing": True}}),
            ]:
                response = await client.post(f"{PATH}/accounts/{suffix}", json=body)
                assert response.status_code == 422, response.text
                assert response.json()["error"]["code"] == "validation_error"
