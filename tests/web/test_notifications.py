"""HTTP-контракт каналов, правил и доставок Telegram."""

from uuid import uuid4

from tests.fixtures.services import FAKE_TG
from tests.web._sections import READ, WRITE, assert_errors, auth

from identity_hub import IdentityCreate, IdentityHub
from identity_hub.read.events import EventFilters
from identity_hub.web import create_identity_api

BASE = "/v1/spaces/visible/notifications"
TOKEN = "1234:initial-bot-token"
NEW_TOKEN = "5678:changed-bot-token"


class Telegram:
    def __init__(self):
        self.messages = []

    async def send_message(self, bot_token, chat_id, text, *, thread_id=None):
        self.messages.append((bot_token.get_secret_value(), chat_id, text, thread_id))


async def test_notifications(api_client, account_backend):
    telegram = Telegram()
    async with IdentityHub(**account_backend, services=[FAKE_TG], telegram_transport=telegram) as hub:
        space = await hub.spaces.ensure("visible")
        api = create_identity_api(hub=hub, auth=auth, include={"notifications"})
        async with api_client(api) as client:
            channels = BASE + "/channels"
            channel_data = {"title": "Операции", "chat_id": -100, "bot_token": TOKEN, "thread_id": 5}
            await assert_errors(client, "GET", channels)
            await assert_errors(client, "POST", channels, write=True, json=channel_data, invalid={"json": {}})
            created = await client.post(channels, json=channel_data, headers=WRITE)
            assert created.status_code == 201, created.text
            assert TOKEN not in created.text
            channel_id = created.json()["id"]
            channel = f"{channels}/{channel_id}"
            for method, path, body, invalid in [
                ("PATCH", "", {"thread_id": None, "bot_token": NEW_TOKEN}, {"chat_id": {}}),
                ("POST", "/enabled", {"enabled": False}, {"enabled": {}}),
                ("POST", "/test", {"text": "Проба"}, {"text": ""}),
            ]:
                url = channel + path
                await assert_errors(client, method, url, write=True, json=body, invalid={"json": invalid})
                response = await client.request(method, url, json=body, headers=WRITE)
                assert response.status_code == 204, response.text
                missing = f"{channels}/{uuid4()}{path}"
                assert (await client.request(method, missing, json=body, headers=WRITE)).status_code == 404

            assert telegram.messages == [(NEW_TOKEN, -100, "Проба", None)]
            listed = await client.get(channels, headers=READ)
            assert listed.status_code == 200
            assert TOKEN not in listed.text and NEW_TOKEN not in listed.text
            (item,) = listed.json()
            assert item["chat_id"] == -100
            assert item["thread_id"] is None and item["enabled"] is False
            assert "bot_token" not in item
            assert (
                await client.post(channel + "/enabled", json={"enabled": True}, headers=WRITE)
            ).status_code == 204

            rules = BASE + "/rules"
            rule_data = {
                "channel_id": channel_id,
                "name": "Регистрации",
                "min_severity": "info",
                "event_types": ["identity.registered"],
            }
            await assert_errors(client, "GET", rules)
            await assert_errors(
                client,
                "POST",
                rules,
                write=True,
                json=rule_data,
                invalid={"json": rule_data | {"event_types": []}},
            )
            created = await client.post(rules, json=rule_data, headers=WRITE)
            assert created.status_code == 201, created.text
            rule_id = created.json()["id"]
            rule = f"{rules}/{rule_id}"
            edit = {"name": "Обновлённое правило", "template": "Новая регистрация"}
            await assert_errors(
                client, "PATCH", rule, write=True, json=edit, invalid={"json": {"event_types": None}}
            )
            assert (await client.patch(rule, json=edit, headers=WRITE)).status_code == 204
            (item,) = (await client.get(rules, headers=READ)).json()
            assert (item["name"], item["template"], item["created_by"]) == (
                edit["name"],
                edit["template"],
                "Оператор",
            )
            delivery = BASE + "/deliveries"
            await assert_errors(client, "GET", delivery, invalid={"params": {"limit": 201}})
            for ref in ("one", "two"):
                await space.identities.create(
                    IdentityCreate(service=FAKE_TG.name, external_ref=ref), actor="test"
                )
            await hub.dispatcher.drain()
            page = await client.get(delivery, headers=READ, params={"limit": 1})
            assert page.status_code == 200, page.text
            (sent,) = page.json()["items"]
            assert sent["rule_id"] == rule_id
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

            await assert_errors(client, "DELETE", rule, write=True)
            assert (await client.delete(rule, headers=WRITE)).status_code == 204
            assert (await client.delete(rule, headers=WRITE)).status_code == 404
            assert (await client.get(rules, headers=READ)).json() == []
            events = await space.admin.event_page(
                filters=EventFilters(type="admin.integration.changed", include_journal=True)
            )
            assert {event.actor for event in events.items} == {"Оператор"}
