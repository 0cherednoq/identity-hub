"""HTTP-контракт вебхуков, ротации и журнала доставок."""

from uuid import uuid4

import httpx
from tests.fixtures.services import FAKE_TG
from tests.web._sections import READ, WRITE, assert_errors, auth

from identity_hub import IdentityCreate, IdentityHub
from identity_hub.dispatch.webhooks import SIGNATURE_HEADER, verify_signature
from identity_hub.read.events import EventFilters
from identity_hub.web import create_identity_api

BASE = "/v1/spaces/visible/webhooks"
OLD = "initial-signing-key"
NEW = "new-signing-key"


async def test_webhooks(api_client, account_backend, monkeypatch):
    attempts = []

    def receive(request):
        attempts.append(request)
        return httpx.Response(202)

    async with IdentityHub(**account_backend, services=[FAKE_TG]) as hub:
        monkeypatch.setattr(
            hub._webhook_dispatcher,
            "client",
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(receive)),
        )
        space = await hub.spaces.ensure("visible")
        api = create_identity_api(hub=hub, auth=auth, include={"webhooks"})
        async with api_client(api) as client:
            endpoints = BASE + "/endpoints"
            endpoint_data = {
                "url": "https://example.test/hook?key=only-in-target",
                "event_types": ["identity.registered"],
                "ordered": True,
            }
            create = endpoint_data | {"secret": OLD}
            await assert_errors(client, "GET", endpoints)
            await assert_errors(
                client,
                "POST",
                endpoints,
                write=True,
                json=create,
                invalid={"json": endpoint_data | {"secret": ""}},
            )
            created = await client.post(endpoints, json=create, headers=WRITE)
            assert created.status_code == 201, created.text
            assert OLD not in created.text
            endpoint_id = created.json()["id"]
            endpoint = f"{endpoints}/{endpoint_id}"
            edit = endpoint_data | {"description": "Обновлённый адрес"}
            for method, path, body, invalid, status in [
                ("PUT", "", edit, {"json": {"url": "https://["}}, 204),
                ("POST", "/enabled", {"enabled": False, "reason": "Проверка"}, {"json": {}}, 204),
                (
                    "POST",
                    "/rotate-secret",
                    {"secret": NEW, "overlap": "PT10M"},
                    {"json": {"secret": NEW, "overlap": -1}},
                    204,
                ),
                ("POST", "/test", None, None, 200),
            ]:
                url = endpoint + path
                options = {} if body is None else {"json": body}
                await assert_errors(client, method, url, write=True, invalid=invalid, **options)
                result = await client.request(method, url, headers=WRITE, **options)
                assert result.status_code == status, result.text
                missing = f"{endpoints}/{uuid4()}{path}"
                assert (await client.request(method, missing, headers=WRITE, **options)).status_code == 404
                if path == "/test":
                    assert result.json() == {"response_code": 202}

            probe = attempts.pop()
            assert verify_signature(probe.content, probe.headers[SIGNATURE_HEADER], NEW)
            response = await client.get(endpoints, headers=READ)
            assert response.status_code == 200
            assert all(secret not in response.text for secret in (OLD, NEW, "only-in-target"))
            (listed,) = response.json()
            assert listed["description"] == edit["description"]
            assert listed["enabled"] is False and listed["ordered"] is True
            assert listed["masked_target"] == "https://example.test/…"
            assert "secret" not in listed
            enabled = await client.post(endpoint + "/enabled", headers=WRITE, json={"enabled": True})
            assert enabled.status_code == 204

            delivery = BASE + "/deliveries"
            await assert_errors(client, "GET", delivery, invalid={"params": {"limit": 0}})
            for ref in ("one", "two"):
                await space.identities.create(
                    IdentityCreate(service=FAKE_TG.name, external_ref=ref), actor="test"
                )
            await hub.dispatcher.drain()
            assert len(attempts) == 2
            for attempt in attempts:
                signature = attempt.headers[SIGNATURE_HEADER]
                assert verify_signature(attempt.content, signature, OLD)
                assert verify_signature(attempt.content, signature, NEW)
            page = await client.get(delivery, headers=READ, params={"limit": 1})
            assert page.status_code == 200, page.text
            (sent,) = page.json()["items"]
            assert sent["endpoint_id"] == endpoint_id and sent["response_code"] == 202
            at, id = page.json()["next_before"]
            following = await client.get(delivery, headers=READ, params={"before_at": at, "before_id": id})
            assert following.status_code == 200
            assert following.json()["items"][0]["id"] != sent["id"]
            retry = f"{delivery}/{sent['id']}/retry"
            await assert_errors(client, "POST", retry, write=True)
            assert (await client.post(retry, headers=WRITE)).status_code == 204
            assert (await client.post(f"{delivery}/0/retry", headers=WRITE)).status_code == 404
            assert any(
                item["status"] == "pending"
                for item in (await client.get(delivery, headers=READ)).json()["items"]
            )
            events = await space.admin.event_page(
                filters=EventFilters(type="admin.integration.changed", include_journal=True)
            )
            assert {event.actor for event in events.items} == {"Оператор"}
