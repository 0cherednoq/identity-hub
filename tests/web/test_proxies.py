"""HTTP-раздел прокси: группы, импорт, список, карточка, правка, правила и замена."""

from dataclasses import replace
from uuid import UUID, uuid4

from tests.fixtures.api import register
from tests.fixtures.services import FAKE_TG
from tests.web._sections import READ, WRITE, assert_errors
from tests.web._sections import auth as space_auth

from identity_hub import (
    IdentityHub,
    ProxyAfterUnbindRule,
    ProxyPolicy,
    ProxyRules,
    ProxyStatus,
)
from identity_hub.web import Principal, create_identity_api

BASE = "/v1/spaces/visible"
OWNER = {"x-user": "owner"}
# Блок «После отвязки» закрыт кодом сервиса, остальные меняются через API.
SERVICE = replace(FAKE_TG, proxy_policy=ProxyPolicy(rules=ProxyRules(after_unbind=ProxyAfterUnbindRule())))


def auth(request):
    if request.headers.get("x-user") == "owner":
        return Principal("Владелец", frozenset({"read", "write"}))
    return space_auth(request)


async def test_groups_import_list_card_and_edit(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FAKE_TG]) as hub:
        space = await hub.spaces.ensure("visible")
        async with api_client(create_identity_api(hub=hub, auth=auth, include={"proxies"})) as client:
            groups = f"{BASE}/proxies/groups"
            body = {"name": "gate", "title": "Шлюз", "access": ["fake_tg"], "default_kind": "mobile"}
            await assert_errors(client, "GET", groups)
            await assert_errors(
                client, "POST", groups, write=True, json=body, invalid={"json": {"title": "x"}}
            )
            created = await client.post(groups, headers=WRITE, json=body)
            assert created.status_code == 201, created.text
            assert created.json() | {"created_at": None, "updated_at": None} == {
                "name": "gate",
                "title": "Шлюз",
                "access": ["fake_tg"],
                "provider_url": None,
                "default_kind": "mobile",
                "capacity_accounting": "allocations",
                "revision": 1,
                "created_at": None,
                "updated_at": None,
            }
            again = await client.post(groups, headers=WRITE, json=body)
            assert (again.status_code, again.json()["error"]["code"]) == (409, "already_exists")
            patched = await client.patch(
                f"{groups}/gate", headers=WRITE, json={"title": "Новый", "access": None}
            )
            assert patched.status_code == 200, patched.text
            assert (patched.json()["title"], patched.json()["access"]) == ("Новый", None)
            assert patched.json()["default_kind"] == "mobile"
            await assert_errors(
                client,
                "PATCH",
                f"{groups}/gate",
                write=True,
                json={"title": "x"},
                invalid={"json": {"title": ""}},
            )
            assert (
                await client.patch(f"{groups}/none", headers=WRITE, json={"title": "x"})
            ).status_code == 404
            listed = await client.get(groups, headers=READ)
            assert [group["name"] for group in listed.json()] == ["gate"]

            check_url, import_url = f"{BASE}/proxies/check", f"{BASE}/proxies/import"
            items = {
                "group": "gate",
                "items": [
                    {"url": "http://u:p@1.1.1.1:80", "country": "de"},
                    {"url": "socks5://u2:p2@2.2.2.2:1080", "kind": "datacenter"},
                    {"url": "broken"},
                ],
            }
            await assert_errors(client, "POST", check_url, json=items, invalid={"json": {"items": 1}})
            check = await client.post(check_url, headers=READ, json=items)
            assert check.status_code == 200, check.text
            assert [item["match"] for item in check.json()["items"]] == ["new", "new", "error"]
            items["items"] = items["items"][:2]
            await assert_errors(
                client, "POST", import_url, write=True, json=items, invalid={"json": {"group": 1}}
            )
            written = await client.post(import_url, headers=WRITE, json=items | {"max_identities": None})
            assert written.status_code == 200, written.text
            assert (written.json()["created"], written.json()["updated"]) == (2, 0)
            first, second = (item["id"] for item in written.json()["items"])
            duplicate = await client.post(import_url, headers=WRITE, json=items)
            assert (duplicate.status_code, duplicate.json()["error"]["code"]) == (409, "already_exists")
            update = {
                "group": "gate",
                "items": [{"url": "http://u:new@1.1.1.1:80", "kind": "residential"}],
                "on_existing": "update",
            }
            updated = await client.post(import_url, headers=WRITE, json=update)
            assert (updated.json()["created"], updated.json()["updated"]) == (0, 1), updated.text
            skipped = await client.post(import_url, headers=WRITE, json=items | {"on_conflict": "skip"})
            assert (skipped.json()["created"], skipped.json()["skipped"]) == (0, 2), skipped.text
            plain = await client.post(
                import_url, headers=WRITE, json={"group": "other", "items": [{"url": "http://3.3.3.3:80"}]}
            )
            third = plain.json()["items"][0]["id"]
            assert (await space.proxies.get(UUID(third))).max_identities == 3
            assert (await space.proxies.get(UUID(first))).max_identities is None

            proxies = f"{BASE}/proxies"
            await assert_errors(client, "GET", proxies, invalid={"params": {"scheme": "ftp"}})
            page = await client.get(proxies, headers=READ)
            assert page.status_code == 200, page.text
            assert [item["id"] for item in page.json()["items"]] == [third, second, first]
            assert {group["group"] for group in page.json()["groups"]} == {"gate", "other"}
            assert "password" not in page.json()["items"][0]
            for params, expected in (
                ({"scheme": "socks5"}, [second]),
                ({"kind": "residential"}, [first]),
                ({"country": "de"}, [first]),
                (
                    {"group": "gate", "capacity": "available", "status": "alive", "enabled": "true"},
                    [second, first],
                ),
                ({"capacity": "full"}, []),
            ):
                response = await client.get(proxies, headers=READ, params=params)
                assert [item["id"] for item in response.json()["items"]] == expected, params
            assert (await client.get(proxies, headers=READ, params={"capacity": "x"})).status_code == 422
            one = (await client.get(proxies, headers=READ, params={"limit": 1})).json()
            before_at, before_id = one["next_before"]
            rest = await client.get(
                proxies, headers=READ, params={"limit": 2, "before_at": before_at, "before_id": before_id}
            )
            assert [item["id"] for item in rest.json()["items"]] == [second, first]
            assert rest.json()["next_before"] is None

            card_url = f"{proxies}/{first}"
            await assert_errors(client, "GET", card_url, invalid={"params": {"history_limit": 0}})
            card = await client.get(card_url, headers=READ)
            assert card.status_code == 200, card.text
            assert (card.json()["url"], card.json()["username"], card.json()["password"]) == (
                "http://u:new@1.1.1.1:80",
                "u",
                "new",
            )
            assert card.json()["proxy"]["group"] == "gate" and card.json()["proxy"]["kind"] == "residential"
            assert card.json()["bound_identities"] == [] and card.json()["history"]["items"] == []
            assert (await client.get(f"{proxies}/{uuid4()}", headers=READ)).status_code == 404

            await assert_errors(
                client,
                "PATCH",
                card_url,
                write=True,
                json={"kind": "mobile"},
                invalid={"json": {"kind": "sat"}},
            )
            edited = await client.patch(
                card_url, headers=WRITE, json={"kind": "mobile", "country": "pl", "password": "secret"}
            )
            assert edited.status_code == 200, edited.text
            shown = edited.json()["proxy"]
            assert (shown["kind"], shown["country"], shown["country_source"]) == ("mobile", "PL", "manual")
            assert edited.json()["password"] == "secret"
            assert (await client.patch(card_url, headers=WRITE, json={})).status_code == 422
            missing = await client.patch(f"{proxies}/{uuid4()}", headers=WRITE, json={"kind": "mobile"})
            assert missing.status_code == 404

            enabled_url = f"{card_url}/enabled"
            await assert_errors(
                client,
                "POST",
                enabled_url,
                write=True,
                json={"enabled": True},
                invalid={"json": {"enabled": False}},
            )
            disabled = await client.post(
                enabled_url, headers=WRITE, json={"enabled": False, "reason": "сломан"}
            )
            assert disabled.status_code == 200, disabled.text
            assert disabled.json()["proxy"] | {"disabled_at": None} == disabled.json()["proxy"] | {
                "enabled": False,
                "disabled_reason": "сломан",
                "disabled_by": "Оператор",
                "disabled_at": None,
            }
            enabled = await client.post(enabled_url, headers=WRITE, json={"enabled": True})
            assert enabled.json()["proxy"]["enabled"] is True

            status_url = f"{card_url}/status"
            status = {"status": "dead", "reason": "проверка", "pin_for": 3600}
            await assert_errors(
                client,
                "POST",
                status_url,
                write=True,
                json=status,
                invalid={"json": status | {"status": "x"}},
            )
            overridden = await client.post(status_url, headers=WRITE, json=status)
            assert overridden.status_code == 200, overridden.text
            assert overridden.json()["proxy"]["status"] == "dead"
            assert overridden.json()["proxy"]["pinned_until"] is not None

            not_empty = await client.delete(f"{groups}/gate", headers=WRITE)
            assert not_empty.status_code == 422, not_empty.text
            await client.post(groups, headers=WRITE, json={"name": "empty"})
            await assert_errors(client, "DELETE", f"{groups}/empty", write=True)
            assert (await client.delete(f"{groups}/empty", headers=WRITE)).status_code == 204
            assert (await client.delete(f"{groups}/empty", headers=WRITE)).status_code == 404


async def test_rules_replace_down_and_delete_down(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[SERVICE]) as hub:
        space = await hub.spaces.ensure("visible")
        down = await space.proxies.create("http://down.example:80", group="g", max_identities=None)
        idle = await space.proxies.create("http://idle.example:80", group="g", max_identities=None)
        accounts = []
        for ref in ("a", "b", "c"):
            account = await register(
                space, service="fake_tg", external_ref=ref, lifecycle="ready", session={"auth_key": "k"}
            )
            await space.proxies.rebind(account.identity_id, down.id, reason="начало", actor="test")
            accounts.append(account.identity_id)
        spares = {
            str(
                (await space.proxies.create(f"http://spare{n}.example:80", group="g", max_identities=None)).id
            )
            for n in range(2)
        }

        async with api_client(create_identity_api(hub=hub, auth=auth, include={"proxies"})) as client:
            rules_url = f"{BASE}/services/fake_tg/proxy-rules"
            await assert_errors(client, "GET", rules_url, invalid={"params": {"impact": "x"}})
            current = await client.get(rules_url, headers=READ)
            assert current.status_code == 200, current.text
            assert current.json()["revision"] == 0
            assert current.json()["sources"]["after_unbind"] == "service"
            assert current.json()["sources"]["groups"] == "default" and current.json()["impact"] is None
            with_impact = await client.get(rules_url, headers=READ, params={"impact": "true"})
            assert set(with_impact.json()["impact"]) == {
                "gain",
                "lose",
                "waiting",
                "missing_proxies",
                "free_slots",
            }
            missing = await client.get(f"{BASE}/services/unknown/proxy-rules", headers=READ)
            assert missing.status_code == 404, missing.text

            body = {"revision": 0, "rules": {"groups": ["g"], "assignment": {"mode": "one_to_one"}}}
            await assert_errors(
                client,
                "POST",
                rules_url,
                write=True,
                json=body | {"dry_run": True},
                invalid={"json": {"revision": -1, "rules": {}}},
            )
            locked = await client.post(
                rules_url, headers=OWNER, json={"revision": 0, "rules": {"after_unbind": {"action": "rest"}}}
            )
            assert locked.status_code == 422, locked.text
            locked = await client.post(
                rules_url,
                headers=OWNER,
                json={"revision": 0, "rules": {"after_unbind": {"action": "return"}}},
            )
            assert locked.status_code == 422 and "задан в коде" in locked.json()["error"]["message"]
            # Правила общие для сервиса во всех пространствах: сохранить их может только пользователь без
            # ограничения пространств, расчёт доступен в своём пространстве.
            assert (await client.post(rules_url, headers=WRITE, json=body)).status_code == 403
            planned = await client.post(rules_url, headers=WRITE, json=body | {"dry_run": True})
            assert planned.status_code == 200, planned.text
            assert planned.json()["rules"]["groups"] == ["g"] and planned.json()["impact"] is not None
            assert (await client.get(rules_url, headers=READ)).json()["revision"] == 0
            saved = await client.post(rules_url, headers=OWNER, json=body)
            assert saved.status_code == 200, saved.text
            assert (saved.json()["revision"], saved.json()["updated_by"]) == (1, "Владелец")
            assert saved.json()["sources"]["groups"] == "saved"
            assert saved.json()["rules"]["assignment"] == {"mode": "one_to_one", "accounts_per_proxy": None}
            stale = await client.post(rules_url, headers=OWNER, json=body)
            assert (stale.status_code, stale.json()["error"]["code"]) == (409, "concurrent_modification")

            for proxy in (down, idle):
                await space.proxies.override(proxy.id, ProxyStatus.DEAD, reason="не отвечает", actor="test")
            replace_url = f"{BASE}/services/fake_tg/proxies/replace-down"
            await assert_errors(
                client,
                "POST",
                replace_url,
                write=True,
                json={"dry_run": True},
                invalid={"json": {"dry_run": "maybe"}},
            )
            plan = await client.post(replace_url, headers=WRITE, json={"dry_run": True})
            assert plan.status_code == 200, plan.text
            assert (plan.json()["affected"], plan.json()["replaced"], plan.json()["kept"]) == (3, 2, 1)
            assert {change["to_proxy_id"] for change in plan.json()["changes"]} == spares
            done = await client.post(replace_url, headers=WRITE, json={"reason": "кнопка"})
            assert done.status_code == 200, done.text
            assert done.json() == plan.json() | {"dry_run": False}
            for change in done.json()["changes"]:
                card = (await client.get(f"{BASE}/proxies/{change['to_proxy_id']}", headers=READ)).json()
                assert [row["identity_id"] for row in card["bound_identities"]] == [change["identity_id"]]
                assert card["history"]["items"][0]["actor"] == "Оператор"

            delete_url = f"{BASE}/proxies/delete-down"
            await assert_errors(
                client, "POST", delete_url, write=True, json={}, invalid={"json": {"group": 1}}
            )
            deleted = await client.post(delete_url, headers=WRITE, json={"group": "g"})
            assert deleted.status_code == 200, deleted.text
            assert deleted.json() == {"deleted": [str(idle.id)], "rejected": []}
            assert {proxy.id for proxy in (await space.proxies.list()).items} >= {down.id}
