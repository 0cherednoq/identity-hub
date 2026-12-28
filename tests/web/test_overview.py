"""HTTP-контракт обзора, ёмкости, пространств и процессов."""

from pydantic import SecretStr
from tests.fixtures.services import FAKE_TG
from tests.web._sections import READ, WRITE, assert_errors, auth

from identity_hub import IdentityCreate, IdentityHub
from identity_hub.read.events import EventFilters
from identity_hub.web import Principal, create_identity_api

BASE = "/v1/spaces/visible/overview"


async def test_overview(api_client, account_backend):
    def scoped_auth(request):
        if request.headers.get("x-user") == "all":
            return Principal("Наблюдатель")
        if request.headers.get("x-user") == "none":
            return Principal("Наблюдатель", spaces=frozenset())
        return auth(request)

    async with IdentityHub(**account_backend, services=[FAKE_TG]) as hub:
        visible = await hub.spaces.ensure("visible")
        hidden = await hub.spaces.ensure("hidden")
        await hub.spaces.ensure("*")
        await hidden.webhooks.create(
            url="https://example.test/hidden",
            secret=SecretStr("testing"),
            event_types=["identity.registered"],
        )
        for space in (visible, hidden):
            await space.identities.create(
                IdentityCreate(
                    service=FAKE_TG.name,
                    external_ref=space.slug,
                    lifecycle="ready",
                    session={"auth_key": "k"},
                    tags=["box"],
                ),
                actor="test",
            )
        await hub._store.process_events("webhooks", hub._webhook_dispatcher.handle_events, limit=100)
        api = create_identity_api(hub=hub, auth=scoped_auth, include={"overview"})
        async with api_client(api) as client:
            await assert_errors(client, "GET", BASE)
            response = await client.get(BASE, headers=READ, params={"service": FAKE_TG.name})
            assert response.status_code == 200, response.text
            dashboard = response.json()
            assert dashboard["space"]["slug"] == "visible"
            assert dashboard["eligible"] == 1
            response = await client.get(BASE, headers=READ, params={"service": "unknown"})
            assert response.status_code == 404

            pool = BASE + "/pool-capacity"
            body = {"name": "worker-pool", "service": FAKE_TG.name, "tags": ["box"], "capacity_low": 2}
            await assert_errors(client, "POST", pool, json=body, invalid={"json": body | {"max_holders": 0}})
            response = await client.post(pool, headers=READ, json=body)
            assert response.status_code == 200, response.text
            assert response.json() == {
                "pool": "worker-pool",
                "service": FAKE_TG.name,
                "state": "low",
                "eligible": 1,
                "leased": 0,
                "free": 1,
                "low_threshold": 2,
            }
            assert (
                await client.post(pool, headers=READ, json=body | {"service": "unknown"})
            ).status_code == 404

            matrix = "/v1/spaces/matrix"
            await assert_errors(client, "GET", matrix)
            for user, slugs in [
                ("reader", ["*", "visible"]),
                ("all", ["*", "hidden", "visible"]),
                ("none", []),
            ]:
                response = await client.get(matrix, headers={"x-user": user})
                assert response.status_code == 200, response.text
                assert [row["space"]["slug"] for row in response.json()["spaces"]] == slugs
            assert (await client.get(matrix, headers=READ, params={"service": "unknown"})).status_code == 404

            spaces = "/v1/spaces/create"
            body = {"slug": "missing", "title": "Новое пространство"}
            await assert_errors(client, "POST", spaces, write=True, json=body, invalid={"json": {"slug": ""}})
            assert (await client.post(spaces, headers=WRITE, json={"slug": "forbidden"})).status_code == 403
            response = await client.post(spaces, headers=WRITE, json=body)
            assert response.status_code == 201, response.text
            assert response.json() | {"id": None} == body | {"id": None, "timezone": "UTC"}
            assert (await client.post(spaces, headers=WRITE, json=body)).status_code == 409

            background = "/v1/background"
            await assert_errors(client, "GET", background)
            for user, backlog in [("reader", 0), ("none", 0), ("all", 1)]:
                response = await client.get(background, headers={"x-user": user})
                assert response.status_code == 200, response.text
                payload = response.json()
                assert payload["generated_at"]
                webhook = next(item for item in payload["processes"] if item["name"] == "webhooks")
                assert webhook["backlog"] == backlog


async def test_space_update_and_pools(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FAKE_TG]) as hub:
        visible = await hub.spaces.ensure("visible", "Видимое")
        await hub.spaces.ensure("hidden")
        await visible.identities.create(
            IdentityCreate(
                service=FAKE_TG.name, external_ref="box", lifecycle="ready", session={"auth_key": "k"}
            ),
            actor="test",
        )
        lease = await visible.pools.define("worker-pool", service=FAKE_TG.name).acquire()
        api = create_identity_api(hub=hub, auth=auth, include={"overview"})
        async with api_client(api) as client:
            pools = BASE + "/pools"
            await assert_errors(client, "GET", pools, invalid={"params": {"days": 0}})
            assert (await client.get(pools, headers=READ, params={"days": 367})).status_code == 422
            response = await client.get(pools, headers=READ, params={"days": 1})
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["generated_at"] and payload["since"]
            (pool,) = payload["pools"]
            assert pool | {"last_acquired_at": None} == {
                "pool": "worker-pool",
                "service": FAKE_TG.name,
                "active": 1,
                "acquired": 1,
                "last_acquired_at": None,
            }

            url = "/v1/spaces/visible"
            body = {"title": "Основное", "timezone": "Europe/Moscow", "reason": "переезд"}
            await assert_errors(client, "PATCH", url, write=True, json=body, invalid={"json": {"title": ""}})
            for path, status in (("/v1/spaces/hidden", 403), ("/v1/spaces/missing", 404)):
                assert (await client.patch(path, headers=WRITE, json=body)).status_code == status
            bad_zone = await client.patch(url, headers=WRITE, json={"timezone": "Mars/Olympus"})
            assert bad_zone.status_code == 422
            assert (await client.patch(url, headers=WRITE, json={"slug": "other"})).status_code == 422
            response = await client.patch(url, headers=WRITE, json=body)
            assert response.status_code == 200, response.text
            assert response.json() | {"id": None} == {
                "id": None,
                "slug": "visible",
                "title": "Основное",
                "timezone": "Europe/Moscow",
            }
            overview = await client.get(BASE, headers=READ)
            assert overview.json()["space"]["title"] == "Основное"
        page = await visible.admin.event_page(filters=EventFilters(type="space.updated"))
        assert [(item.actor, item.data["reason"]) for item in page.items] == [("Оператор", "переезд")]
        await lease.release()
