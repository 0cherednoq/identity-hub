"""HTTP-контракт карточки, одиночных и массовых команд."""

from datetime import timedelta
from uuid import uuid4

from pydantic import BaseModel

from identity_hub import DataNamespace, IdentityCreate, IdentityHub, Override, Service
from identity_hub.testing import MemoryStore
from identity_hub.web import Principal, create_identity_api


class Profile(BaseModel):
    name: str
    level: int = 0


class Attributes(BaseModel):
    group: str


class Credentials(BaseModel):
    login: str
    password: str


class Session(BaseModel):
    token: str


SERVICE = Service(
    name="farm",
    title="Ферма",
    profile=Profile,
    attributes=Attributes,
    credentials=Credentials,
    credential_kinds={"backup": Credentials},
    session=Session,
    data={"wallet": DataNamespace(Attributes, version=2), "progress": Attributes},
)
PATH = "/v1/spaces/main/accounts"


def auth(request):
    return {
        "reader": Principal("Читатель", spaces=frozenset({"main", "missing"})),
        "writer": Principal(
            "Оператор", permissions=frozenset({"write"}), spaces=frozenset({"main", "missing"})
        ),
    }.get(request.headers.get("x-user"))


async def create_account(space, ref, **kwargs):
    return await space.identities.create(
        IdentityCreate(
            service=SERVICE,
            external_ref=ref,
            profile={"name": "Имя", "level": 4},
            attributes={"group": "А"},
            labels={"farm": 3},
            tags=["original"],
            note="Заметка",
            **kwargs,
        ),
        actor="тест",
    )


async def test_card_returns_values_and_checks_scope(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[SERVICE]) as hub:
        space = await hub.spaces.ensure("main")
        hidden = await hub.spaces.ensure("hidden")
        account = await create_account(space, "card")
        other = await create_account(hidden, "other-card")
        await space.data.save(account.id, "wallet", Attributes(group="Кошелёк"), expected_version=None)
        await space.data.save(account.id, "legacy", Attributes(group="Старое"), expected_version=None)
        await space.secrets.replace_credentials(
            account.id,
            {"login": "main", "password": "example-1"},
            actor="тест",
        )
        await space.secrets.put_credential(
            account.id,
            "backup",
            {"login": "backup", "password": "example-2"},
            actor="тест",
        )
        await space.secrets.replace_session(account.id, {"token": "value-1"}, actor="тест")
        await space.secrets.replace_session(
            account.id,
            {"token": "value-2"},
            slot="backup",
            actor="тест",
        )
        async with api_client(create_identity_api(hub=hub, auth=auth, include={"accounts"})) as client:
            url = f"{PATH}/{account.id}"
            assert (await client.get(url)).status_code == 401
            assert (await client.get(url, headers={"x-user": "writer"})).status_code == 403
            client.headers["x-user"] = "reader"
            assert (await client.get(url.replace("/main/", "/hidden/"))).status_code == 403
            assert (await client.get(url.replace("/main/", "/missing/"))).status_code == 404
            assert (await client.get(f"{PATH}/{other.id}")).status_code == 404
            response = await client.get(url)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            card = response.json()
            assert card["id"] == str(account.id)
            assert card["revision"] == (await space.identities.get(account.id)).revision
            assert card["profile"] == {"name": "Имя", "level": 4}
            assert card["attributes"] == {"group": "А"}
            assert card["labels"] == {"farm": 3}
            assert card["tags"] == ["original"]
            assert card["note"] == "Заметка"
            assert {"lifecycle", "availability", "standing", "auth"} <= {
                region["region"] for region in card["regions"]
            }
            assert set(card["data"]) == {"wallet", "progress"}
            assert card["data"]["progress"] is None
            assert card["data"]["wallet"]["value"] == {"group": "Кошелёк"}
            assert card["data"]["wallet"]["schema_version"] == 2
            assert card["data"]["wallet"]["version"] == 1
            assert {row["value"]["password"] for row in card["credentials"]} == {"example-1", "example-2"}
            assert {row["slot"]: row["value"] for row in card["sessions"]} == {
                "default": {"token": "value-1"},
                "backup": {"token": "value-2"},
            }


_COMMANDS = {
    "add_tags": ({"tags": ["new"]}, "tags", ["new", "original"]),
    "remove_tags": ({"tags": ["original"]}, "tags", []),
    "set_tags": ({"tags": ["new"]}, "tags", ["new"]),
    "update_labels": ({"labels": {"new": 2}}, "labels", {"farm": 3, "new": 2}),
    "replace_labels": ({"labels": {"new": 2}}, "labels", {"new": 2}),
    "set_note": ({"note": None}, "note", None),
    "update_profile": ({"profile": {"name": "Новое имя"}}, "profile", {"name": "Новое имя", "level": 4}),
    "replace_profile": ({"profile": {"name": "Новое имя"}}, "profile", {"name": "Новое имя", "level": 0}),
    "replace_attributes": ({"attributes": {"group": "Б"}}, "attributes", {"group": "Б"}),
    "activate": ({}, "lifecycle", "ready"),
    "retire": ({}, "lifecycle", "retired"),
    "set_lifecycle": ({"state": "ready"}, "lifecycle", "ready"),
    "restore_standing": ({"reason": "Исправлено"}, "standing", "good"),
    "ban": ({"reason": "Причина"}, "standing", "banned"),
    "freeze": ({"reason": "Причина"}, "standing", "frozen"),
    "cool_down": ({"for_": 600}, "availability", "cooling"),
    "override": ({"region": "standing", "state": "limited", "reason": "Причина"}, "standing", "limited"),
    "unpin": ({"region": "standing", "reason": "Снять"}, "standing", "limited"),
    "replace_credentials": ({"credentials": {"login": "Оператор", "password": "example"}}, None, None),
    "replace_session": ({"session": {"token": "example"}, "slot": "backup"}, None, None),
    "delete": ({}, None, None),
}


async def test_commands_forward_payload_actor_and_revision(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[SERVICE]) as hub:
        space = await hub.spaces.ensure("main")
        await hub.spaces.ensure("hidden")
        async with api_client(create_identity_api(hub=hub, auth=auth)) as client:
            for action, (params, card_field, expected) in _COMMANDS.items():
                account = await create_account(space, action)
                if action == "restore_standing":
                    await space.identities.ban(account.id, actor="тест", reason="Причина")
                if action == "unpin":
                    await space.identities.override(
                        account.id,
                        Override("standing", "", "limited", "Причина", "тест", timedelta(hours=1)),
                    )
                account = await space.identities.get(account.id)
                card_url = f"{PATH}/{account.id}"
                url = f"{card_url}/commands"
                body = {"action": action, "params": params, "revision": account.revision}
                assert (await client.post(url, json=body)).status_code == 401, action
                response = await client.post(url, json=body, headers={"x-user": "reader"})
                assert response.status_code == 403, (action, response.text)
                writer = {"x-user": "writer"}
                response = await client.post(url.replace("/main/", "/hidden/"), json=body, headers=writer)
                assert response.status_code == 403, (action, response.text)
                response = await client.post(
                    f"{PATH}/{uuid4()}/commands",
                    json={**body, "revision": None},
                    headers=writer,
                )
                assert response.status_code == 404, (action, response.text)
                response = await client.post(
                    url, json={**body, "params": {**params, "unknown": True}}, headers=writer
                )
                assert response.status_code == 422, (action, response.text)
                response = await client.post(
                    url, json={**body, "revision": account.revision + 1}, headers=writer
                )
                assert response.status_code == 409, (action, response.text)
                assert response.json()["error"]["code"] == "revision_conflict"
                response = await client.post(url, json=body, headers=writer)
                assert response.status_code == 200, (action, response.text)
                assert response.json() == {"id": str(account.id), "ok": True, "error": None}
                response = await client.get(card_url, headers={"x-user": "reader"})
                if action == "delete":
                    assert response.status_code == 404, response.text
                    continue
                assert response.status_code == 200, response.text
                card = response.json()
                assert card["revision"] > account.revision
                if card_field is not None:
                    assert card[card_field] == expected, action
                if action == "override":
                    assert any(
                        region["changed_by"] == "Оператор" and region["region"] == "standing"
                        for region in card["regions"]
                    )
                if action == "unpin":
                    assert all(region["pinned_until"] is None for region in card["regions"])
                if action == "replace_session":
                    assert card["sessions"][0]["value"] == params["session"]
                if action == "replace_credentials":
                    assert card["credentials"][0]["value"] == params["credentials"]


async def test_bulk_supports_ids_filters_and_partial_failure(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[SERVICE]) as hub:
        space = await hub.spaces.ensure("main")
        await hub.spaces.ensure("hidden")
        first = await create_account(space, "bulk-first")
        second = await create_account(space, "bulk-second", lifecycle="retired")
        absent = str(uuid4())
        url = f"{PATH}/bulk"
        body = {"ids": [str(first.id), absent], "action": "activate"}
        async with api_client(create_identity_api(hub=hub, auth=auth)) as client:
            assert (await client.post(url, json=body)).status_code == 401
            assert (await client.post(url, json=body, headers={"x-user": "reader"})).status_code == 403
            client.headers["x-user"] = "writer"
            assert (await client.post(url.replace("/main/", "/hidden/"), json=body)).status_code == 403
            assert (await client.post(url.replace("/main/", "/missing/"), json=body)).status_code == 404
            for invalid in [
                {**body, "q": ""},
                {"action": "activate"},
                {**body, "ids": [absent] * 501},
                {**body, "action": "wrong"},
                {"action": "delete", "filters": {"unknown": True}},
            ]:
                response = await client.post(url, json=invalid)
                assert response.status_code == 422, response.text

            response = await client.post(url, json=body)
            assert response.status_code == 200, response.text
            rows = {row["id"]: row for row in response.json()["results"]}
            assert rows[str(first.id)]["ok"]
            assert not rows[absent]["ok"]
            assert rows[absent]["error"]["code"] == "not_found"
            assert (await space.identities.get(first.id)).lifecycle == "ready"

            response = await client.post(
                url,
                json={
                    "service": "farm",
                    "q": "bulk-",
                    "filters": {"lifecycle": ["ready"]},
                    "action": "retire",
                    "params": {"reason": "Снять с работы"},
                },
            )
            assert response.status_code == 200, response.text
            assert response.json()["results"] == [{"id": str(first.id), "ok": True, "error": None}]
            assert (await space.identities.get(first.id)).lifecycle == "retired"

            response = await client.post(
                url,
                json={
                    "ids": [str(second.id), absent],
                    "action": "add_tags",
                    "params": {"tags": ["bulk"]},
                },
            )
            assert response.status_code == 200, response.text
            rows = {row["id"]: row for row in response.json()["results"]}
            assert rows[str(second.id)]["ok"]
            assert rows[absent]["error"]["code"] == "not_found"
            assert "bulk" in (await space.identities.get(second.id)).tags


async def test_bulk_rejects_truncated_selection(api_client):
    async with IdentityHub(store=MemoryStore(), services=[SERVICE]) as hub:
        space = await hub.spaces.ensure("main")
        await space.identities.create_many(
            [
                IdentityCreate(
                    service=SERVICE,
                    external_ref=f"limit-{n}",
                    profile={"name": "Имя"},
                    attributes={"group": "А"},
                )
                for n in range(501)
            ],
            actor="тест",
        )
        async with api_client(create_identity_api(hub=hub, auth=auth)) as client:
            response = await client.post(
                f"{PATH}/bulk",
                json={"q": "limit-", "action": "delete"},
                headers={"x-user": "writer"},
            )
            assert response.status_code == 422, response.text
        assert await space.identities.count() == 501
