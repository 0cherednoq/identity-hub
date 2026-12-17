"""HTTP-контракт аренд и отзыв отдельно от воркера."""

from dataclasses import replace
from uuid import uuid4

from tests.fixtures.services import FAKE_TG
from tests.web._sections import READ, WRITE, assert_errors, auth

from identity_hub import IdentityCreate, IdentityHub
from identity_hub.read.events import EventFilters
from identity_hub.web import create_identity_api

BASE = "/v1/spaces/visible/leases"
SERVICE = replace(FAKE_TG, max_holders=None)


async def test_leases(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[SERVICE]) as hub:
        space = await hub.spaces.ensure("visible")
        account = await space.identities.create(
            IdentityCreate(
                service=SERVICE.name, external_ref="box", lifecycle="ready", session={"auth_key": "k"}
            ),
            actor="test",
        )
        pool = space.pools.define("worker-pool", service=SERVICE.name)
        first = await pool.acquire()
        second = await pool.acquire()
        api = create_identity_api(hub=hub, auth=auth, include={"leases"})
        async with api_client(api) as client:
            await assert_errors(client, "GET", BASE, invalid={"params": {"group_by": "unknown"}})
            await assert_errors(client, "GET", BASE + "/history", invalid={"params": {"limit": 0}})
            single = f"{BASE}/{first.lease_id}/revoke"
            account_url = f"{BASE}/accounts/{account.id}/revoke"
            reason = {"reason": "Проверка отзыва"}
            for url in (single, account_url):
                await assert_errors(
                    client, "POST", url, write=True, json=reason, invalid={"json": {"reason": ""}}
                )

            dashboard = await client.get(BASE, headers=READ, params={"pool": "worker-pool"})
            assert dashboard.status_code == 200, dashboard.text
            assert {item["lease_id"] for item in dashboard.json()["live"]} == {
                str(first.lease_id),
                str(second.lease_id),
            }
            assert (await client.post(single, headers=WRITE, json=reason)).json() == {"revoked": True}
            dashboard = await client.get(BASE, headers=READ)
            assert [item["lease_id"] for item in dashboard.json()["live"]] == [str(second.lease_id)]
            assert (await client.post(single, headers=WRITE, json=reason)).status_code == 404
            assert (await client.post(account_url, headers=WRITE, json=reason)).json() == {"revoked": True}
            assert (await client.get(BASE, headers=READ)).json()["live"] == []
            assert (await client.post(account_url, headers=WRITE, json=reason)).json() == {"revoked": False}
            missing = f"{BASE}/accounts/{uuid4()}/revoke"
            assert (await client.post(missing, headers=WRITE, json=reason)).status_code == 404

            params = {"limit": 1, "pool": "worker-pool"}
            page = await client.get(BASE + "/history", headers=READ, params=params)
            assert page.status_code == 200, page.text
            payload = page.json()
            (item,) = payload["items"]
            assert item["end_reason"] == "revoked"
            assert "token" not in item
            at, id = payload["next_before"]
            params.update(before_at=at, before_id=id)
            next_page = await client.get(BASE + "/history", headers=READ, params=params)
            assert next_page.json()["next_before"] is None
            assert next_page.json()["items"][0]["lease_id"] != item["lease_id"]
            events = await space.admin.event_page(filters=EventFilters(include_journal=True))
            assert {event.actor for event in events.items if event.type == "lease.revoked"} == {"Оператор"}
