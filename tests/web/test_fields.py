"""HTTP-контракт итогов, истории и рядов полей, ручной правки данных из карточки."""

from datetime import timedelta
from decimal import Decimal
from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, Field
from tests.web._sections import READ, WRITE, assert_errors, auth

from identity_hub import DataField, DataNamespace, IdentityCreate, IdentityHub, Service
from identity_hub.web import create_identity_api


class Wallet(BaseModel):
    coins: Annotated[int, DataField("Монеты", history=True, aggregate={"sum", "avg", "min", "max"})] = 0
    note: Annotated[str | None, DataField("Заметка", history=True), Field(max_length=64)] = None
    level: int = 0


FARM = Service(name="farm", title="Ферма", data={"farm.wallet": DataNamespace(Wallet)})
COINS = "data.farm.wallet.coins"
SPACE = "/v1/spaces/visible"


async def create_account(space, ref, coins, *, tags=()):
    account = await space.identities.create(
        IdentityCreate(service=FARM, external_ref=ref, tags=list(tags)), actor="тест"
    )
    await space.data.patch(account.id, "farm.wallet", {"coins": coins}, actor="sync")
    return account


async def test_aggregate_uses_list_conditions(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FARM]) as hub:
        space = await hub.spaces.ensure("visible")
        await hub.spaces.ensure("hidden")
        await create_account(space, "first", 100, tags=["daily"])
        await create_account(space, "second", 200, tags=["daily"])
        banned = await create_account(space, "third", 400, tags=["daily"])
        await create_account(space, "fourth", 800)
        await space.identities.ban(banned.id, reason="Причина", actor="тест")
        url = f"{SPACE}/services/farm/accounts/aggregate"
        conditions = {"q": "tag:daily", "filters": {"standing": ["good"]}}
        body = conditions | {
            "measures": [{"field": COINS, "action": "sum"}, {"field": COINS, "action": "count"}]
        }
        api = create_identity_api(hub=hub, auth=auth, include={"fields", "accounts"})
        async with api_client(api) as client:
            await assert_errors(
                client,
                "POST",
                url,
                json=body,
                invalid={"json": body | {"measures": [{"field": COINS, "action": "median"}]}},
            )
            for invalid in [
                body | {"filters": {"unknown": True}},
                body | {"measures": [{"field": "data.farm.wallet.level", "action": "sum"}]},
                body | {"q": "service:other"},
                body | {"extra": 1},
            ]:
                response = await client.post(url, headers=READ, json=invalid)
                assert response.status_code == 422, response.text
            response = await client.post(url.replace("/farm/", "/unknown/"), headers=READ, json=body)
            assert response.status_code == 404, response.text

            response = await client.post(url, headers=READ, json=body)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            total = response.json()["total"]
            listed = await client.post(
                f"{SPACE}/accounts/query", headers=READ, json=conditions | {"service": "farm"}
            )
            assert listed.status_code == 200, listed.text
            assert total["accounts"] == listed.json()["total"] == 2
            coins, count = total["measures"]
            assert Decimal(coins["value"]) == 300
            assert (coins["with_value"], coins["invalid"]) == (2, 0)
            assert count["value"] == 2
            assert response.json()["groups"] == []

            response = await client.post(
                url,
                headers=READ,
                json={"measures": [{"field": COINS, "action": "sum"}], "group_by": "standing"},
            )
            assert response.status_code == 200, response.text
            groups = {
                group["key"]: (group["accounts"], Decimal(group["measures"][0]["value"]))
                for group in response.json()["groups"]
            }
            assert groups == {"good": (3, Decimal(1100)), "banned": (1, Decimal(400))}


async def test_history_pages_and_period(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FARM]) as hub:
        space = await hub.spaces.ensure("visible")
        hidden = await hub.spaces.ensure("hidden")
        account = await create_account(space, "history", 100)
        other = await create_account(hidden, "other", 1)
        await space.data.increment(account.id, "farm.wallet", {"coins": 50}, actor="worker")
        url = f"{SPACE}/accounts/{account.id}/fields/{COINS}/history"
        api = create_identity_api(hub=hub, auth=auth, include={"fields"})
        async with api_client(api) as client:
            await assert_errors(client, "GET", url, invalid={"params": {"limit": 0}})
            for invalid in [
                {"cursor": "broken"},
                {"start": "2026-01-01T00:00:00"},
            ]:
                response = await client.get(url, headers=READ, params=invalid)
                assert response.status_code == 422, response.text
            response = await client.get(url.replace(COINS, "data.farm.wallet.level"), headers=READ)
            assert response.status_code == 422, response.text
            for missing in [
                url.replace(str(account.id), str(uuid4())),
                url.replace(str(account.id), str(other.id)),
            ]:
                response = await client.get(missing, headers=READ)
                assert response.status_code == 404, response.text

            response = await client.get(url, headers=READ, params={"limit": 1})
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            page = response.json()
            (latest,) = page["items"]
            assert latest["kind"] == "change"
            assert (Decimal(latest["old"]), Decimal(latest["new"]), Decimal(latest["delta"])) == (
                100,
                150,
                50,
            )
            assert latest["actor"] == "worker"
            assert page["next_cursor"]
            response = await client.get(url, headers=READ, params={"limit": 1, "cursor": page["next_cursor"]})
            assert response.status_code == 200, response.text
            page = response.json()
            (first,) = page["items"]
            assert (first["kind"], Decimal(first["new"]), first["delta"]) == ("initial", 100, None)
            assert page["next_cursor"] is None

            later = (hub.clock.now() + timedelta(hours=1)).isoformat()
            response = await client.get(url, headers=READ, params={"start": later})
            assert response.status_code == 200, response.text
            assert response.json() == {"items": [], "next_cursor": None}


async def test_patch_data_command_writes_correction(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FARM]) as hub:
        space = await hub.spaces.ensure("visible")
        await hub.spaces.ensure("hidden")
        account = await create_account(space, "card", 100)
        url = f"{SPACE}/accounts/{account.id}/commands"
        params = {"namespace": "farm.wallet", "changes": {"coins": 90}, "reason": "сверка"}
        body = {"action": "patch_data", "params": params}
        api = create_identity_api(hub=hub, auth=auth, include={"fields", "accounts"})
        async with api_client(api) as client:
            await assert_errors(
                client,
                "POST",
                url,
                write=True,
                json=body,
                invalid={"json": {"action": "patch_data", "params": params | {"reason": " "}}},
            )
            for invalid in [
                {"action": "patch_data", "params": {"namespace": "farm.wallet", "changes": {"coins": 90}}},
                body | {"revision": 1},
                {"action": "patch_data", "params": params | {"changes": {"unknown": 1}}},
                {"action": "patch_data", "params": params | {"changes": {"coins": "много"}}},
            ]:
                response = await client.post(url, headers=WRITE, json=invalid)
                assert response.status_code == 422, response.text
            response = await client.post(url.replace(str(account.id), str(uuid4())), headers=WRITE, json=body)
            assert response.status_code == 404, response.text
            response = await client.post(
                url, headers=WRITE, json={"action": "patch_data", "params": params | {"expected_version": 9}}
            )
            assert response.status_code == 409, response.text

            response = await client.post(url, headers=WRITE, json=body)
            assert response.status_code == 200, response.text
            assert response.json() == {"id": str(account.id), "ok": True, "error": None}
            # Текстовое поле и поле без истории правятся без причины.
            response = await client.post(
                url,
                headers=WRITE,
                json={
                    "action": "patch_data",
                    "params": {"namespace": "farm.wallet", "changes": {"note": "ручная", "level": 3}},
                },
            )
            assert response.status_code == 200, response.text

        page = await space.fields.history(account.id, COINS)
        latest = page.items[0]
        assert (latest.kind, latest.delta, latest.actor, latest.reason) == (
            "correction",
            Decimal(-10),
            "Оператор",
            "сверка",
        )
        (note,) = (await space.fields.history(account.id, "data.farm.wallet.note")).items
        assert (note.kind, note.new) == ("initial", "ручная")
        record = await space.data.load(account.id, "farm.wallet", Wallet)
        assert record is not None
        assert record.value == Wallet(coins=90, note="ручная", level=3)


async def test_series_and_rebuild_hours(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FARM]) as hub:
        space = await hub.spaces.ensure("visible")
        await hub.spaces.ensure("hidden")
        account = await create_account(space, "series", 100)
        await space.data.increment(account.id, "farm.wallet", {"coins": 50}, actor="worker")
        now = hub.clock.now()
        rebuild = f"{SPACE}/fields/rebuild-hours"
        period = {
            "start": (now - timedelta(hours=2)).isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        }
        series = f"{SPACE}/services/farm/fields/{COINS}/series"
        params = {"start": (now - timedelta(hours=4)).isoformat(), "end": period["end"]}
        api = create_identity_api(hub=hub, auth=auth, include={"fields"})
        async with api_client(api) as client:
            await assert_errors(
                client,
                "POST",
                rebuild,
                write=True,
                json=period,
                invalid={"json": {"start": period["end"], "end": period["start"]}},
            )
            response = await client.post(
                rebuild, headers=WRITE, json=period | {"start": "2026-01-01T00:00:00"}
            )
            assert response.status_code == 422, response.text
            response = await client.post(rebuild, headers=WRITE, json=period)
            assert response.status_code == 200, response.text
            assert response.json()["rows"] >= 1

            await assert_errors(
                client, "GET", series, params=params, invalid={"params": params | {"mode": "total"}}
            )
            for invalid in [
                params | {"bucket": "week"},
                params | {"end": params["start"]},
                {"start": params["start"]},
            ]:
                response = await client.get(series, headers=READ, params=invalid)
                assert response.status_code == 422, response.text
            response = await client.get(
                series.replace(COINS, "data.farm.wallet.note"), headers=READ, params=params
            )
            assert response.status_code == 422, response.text
            response = await client.get(series.replace("/farm/", "/unknown/"), headers=READ, params=params)
            assert response.status_code == 404, response.text

            response = await client.get(series, headers=READ, params=params)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            points = response.json()["points"]
            # Час до пересчитанного периода не считался: точка null, а не ноль.
            assert points[0]["value"] is None
            changed = [point for point in points if point["value"] is not None and Decimal(point["value"])]
            assert [(Decimal(point["increase"]), point["changes"]) for point in changed] == [(50, 1)]

            response = await client.get(
                series, headers=READ, params=params | {"mode": "balance", "bucket": "day"}
            )
            assert response.status_code == 200, response.text
            assert all(point["value"] is None for point in response.json()["points"])
