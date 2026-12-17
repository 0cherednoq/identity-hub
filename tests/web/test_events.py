"""HTTP-контракт журнала событий."""

from uuid import uuid4

from tests.fixtures.services import FAKE_TG
from tests.web._sections import READ, assert_errors, auth

from identity_hub import IdentityCreate, IdentityHub
from identity_hub.web import create_identity_api

BASE = "/v1/spaces/visible/events"


async def test_events(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FAKE_TG]) as hub:
        space = await hub.spaces.ensure("visible")
        hidden = await hub.spaces.ensure("hidden")
        for handle, ref in [(space, "one"), (space, "two"), (hidden, "hidden")]:
            await handle.identities.create(
                IdentityCreate(service=FAKE_TG.name, external_ref=ref), actor="test"
            )
        foreign = (await hidden.admin.event_page()).items[0].event_id
        api = create_identity_api(hub=hub, auth=auth, include={"events"})
        async with api_client(api) as client:
            await assert_errors(
                client, "GET", BASE, invalid={"params": {"before_at": "2026-01-01T00:00:00Z"}}
            )
            response = await client.get(
                BASE, headers=READ, params={"type": "identity.registered", "actor": "test", "limit": 1}
            )
            assert response.status_code == 200, response.text
            first = response.json()
            (item,) = first["items"]
            assert item["actor"] == "test"
            at, id = first["next_before"]
            second = await client.get(
                BASE,
                headers=READ,
                params={
                    "type": "identity.registered",
                    "actor": "test",
                    "limit": 1,
                    "before_at": at,
                    "before_id": id,
                },
            )
            assert second.status_code == 200, second.text
            assert second.json()["next_before"] is None
            assert second.json()["items"][0]["event_id"] != id
            url = f"{BASE}/{id}"
            await assert_errors(client, "GET", url)
            detail = await client.get(url, headers=READ)
            assert detail.status_code == 200
            assert detail.json() == item
            for missing in (uuid4(), foreign):
                assert (await client.get(f"{BASE}/{missing}", headers=READ)).status_code == 404
