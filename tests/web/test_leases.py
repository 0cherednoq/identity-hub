"""HTTP-контракт аренд и отзыв отдельно от воркера."""

import logging
from dataclasses import replace
from datetime import timedelta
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


async def test_lease_logs(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[SERVICE]) as hub:
        space = await hub.spaces.ensure("visible")
        await space.identities.create(
            IdentityCreate(
                service=SERVICE.name, external_ref="box", lifecycle="ready", session={"auth_key": "k"}
            ),
            actor="test",
        )
        lease = await space.pools.define("worker-pool", service=SERVICE.name).acquire()
        async with space._tx(own=True) as tx:
            start = await tx.now()
            await tx.insert_lease_logs(
                [
                    {
                        "lease_id": lease.lease_id,
                        "identity_id": lease.identity_id,
                        "ts": start + timedelta(seconds=n),
                        "level": level,
                        "message": f"шаг {n}",
                        "fields": {"step": n},
                    }
                    for n, level in enumerate([logging.INFO, logging.WARNING, logging.ERROR])
                ]
            )
        url = f"{BASE}/{lease.lease_id}/logs"
        api = create_identity_api(hub=hub, auth=auth, include={"leases"})
        async with api_client(api) as client:
            await assert_errors(client, "GET", url, invalid={"params": {"limit": 0}})
            assert (
                await client.get(url, headers=READ, params={"since": "2026-01-01T00:00:00"})
            ).status_code == 422

            page = await client.get(url, headers=READ, params={"limit": 2})
            assert page.status_code == 200, page.text
            payload = page.json()
            assert [item["message"] for item in payload["items"]] == ["шаг 0", "шаг 1"]
            assert payload["items"][0]["level_name"] == "INFO"
            assert payload["items"][0]["fields"] == {"step": 0}
            assert payload["next_after"] == payload["items"][-1]["id"]
            rest = await client.get(url, headers=READ, params={"after": payload["next_after"]})
            assert [item["message"] for item in rest.json()["items"]] == ["шаг 2"]
            assert rest.json()["next_after"] is None

            params = {"min_level": logging.WARNING, "until": (start + timedelta(seconds=2)).isoformat()}
            filtered = await client.get(url, headers=READ, params=params)
            assert [item["message"] for item in filtered.json()["items"]] == ["шаг 1"]
            other = await client.get(f"{BASE}/{uuid4()}/logs", headers=READ)
            assert other.json() == {"items": [], "next_after": None}
        await lease.release()
