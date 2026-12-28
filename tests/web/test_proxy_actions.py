"""BN8.2: действия над выбранными прокси, удаление, перенос, проверка, учёт мест и привязка аккаунтов."""

import asyncio
from uuid import UUID, uuid4

from tests.fixtures.api import register
from tests.fixtures.services import FAKE_TG
from tests.web._sections import READ, WRITE, assert_errors, auth

from identity_hub import IdentityHub, ProxyAssignmentRule, ProxyRules, SpaceHandle
from identity_hub.web import create_identity_api

BASE = "/v1/spaces/visible"
BULK = f"{BASE}/proxies/bulk"


async def _proxies(space: SpaceHandle, count: int, group: str = "res") -> list[str]:
    result = await space.proxies.create_many(
        [f"http://{group}{n}.example:80" for n in range(count)], group=group
    )
    return [str(item.id) for item in result.items]


async def _account(space: SpaceHandle, ref: str) -> UUID:
    result = await register(
        space, service="fake_tg", external_ref=ref, lifecycle="ready", session={"auth_key": "k"}
    )
    return result.identity_id


async def _until(condition) -> None:
    """Ждать фоновую проверку до 5 секунд."""
    for _ in range(250):
        if await condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("фоновая проверка не закончилась")


async def test_bulk_actions_by_ids_and_conditions(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FAKE_TG]) as hub:
        space = await hub.spaces.ensure("visible")
        first, second, third = await _proxies(space, 3)
        bound = await _account(space, "+1")
        await space.proxies.rebind(bound, UUID(first), reason="начало", actor="test")
        async with api_client(create_identity_api(hub=hub, auth=auth, include={"proxies"})) as client:
            body = {"action": "enable", "ids": [first]}
            await assert_errors(
                client,
                "POST",
                BULK,
                write=True,
                json=body,
                invalid={"json": {"action": "rotate_ip", "ids": []}},
            )
            for invalid in (
                {"action": "enable"},
                {"action": "enable", "ids": [first], "filters": {"group": "res"}},
                {"action": "disable", "ids": [first]},
                {"action": "move", "ids": [first], "params": {"group": "x", "extra": 1}},
                {"action": "enable", "ids": [first] * 1001},
                {"action": "enable", "filters": {"capacity": "x"}},
            ):
                response = await client.post(BULK, headers=WRITE, json=invalid)
                assert response.status_code == 422, (invalid, response.text)
                assert response.json()["error"]["code"] == "validation_error"

            disabled = await client.post(
                BULK,
                headers=WRITE,
                json={"action": "disable", "ids": [first, second], "params": {"reason": "работы"}},
            )
            assert disabled.status_code == 200, disabled.text
            assert disabled.json() == {
                "results": [
                    {"id": proxy_id, "ok": True, "error": None} for proxy_id in sorted([first, second])
                ],
                "queued": 0,
            }
            proxy = await space.proxies.get(UUID(first))
            assert (proxy.enabled, proxy.disabled_by) == (False, "Оператор")
            card = (await client.get(f"{BASE}/proxies/{first}", headers=READ)).json()
            assert card["proxy"]["bound_count"] == 1  # без unbind пара остаётся
            enabled = await client.post(
                BULK, headers=WRITE, json={"action": "enable", "filters": {"enabled": False}}
            )
            assert sorted(row["id"] for row in enabled.json()["results"]) == sorted([first, second])

            # Ошибка одного прокси не валит остальные.
            missing = str(uuid4())
            deleted = await client.post(
                BULK, headers=WRITE, json={"action": "delete", "ids": [first, third, missing]}
            )
            assert deleted.status_code == 200, deleted.text
            outcome = {row["id"]: row for row in deleted.json()["results"]}
            assert outcome[third]["ok"] is True
            assert (outcome[first]["ok"], outcome[first]["error"]["code"]) == (False, "validation_error")
            assert outcome[missing]["error"]["code"] == "not_found"
            assert set(outcome[first]["error"]) == {"code", "message", "details"}

            moved = await client.post(
                BULK,
                headers=WRITE,
                json={"action": "move", "filters": {"group": "res"}, "params": {"group": "dc"}},
            )
            assert sorted(row["id"] for row in moved.json()["results"]) == sorted([first, second])
            assert (await space.proxies.get(UUID(second))).group == "dc"
            for action, params, check in (
                ("set_kind", {"kind": "mobile"}, lambda p: p.kind == "mobile"),
                (
                    "set_country",
                    {"country": "de"},
                    lambda p: (p.country, p.country_source) == ("DE", "manual"),
                ),
                (
                    "set_status",
                    {"status": "dead", "reason": "проверка", "pin_for": 60},
                    lambda p: p.status == "dead" and p.pinned_until is not None,
                ),
                ("set_kind", {"kind": None}, lambda p: p.kind is None),
            ):
                response = await client.post(
                    BULK, headers=WRITE, json={"action": action, "ids": [second], "params": params}
                )
                assert response.json()["results"] == [{"id": second, "ok": True, "error": None}], (
                    response.text
                )
                assert check(await space.proxies.get(UUID(second))), action
            wrong = await client.post(
                BULK, headers=WRITE, json={"action": "set_kind", "ids": [second], "params": {"kind": "sat"}}
            )
            assert wrong.status_code == 422, wrong.text

            unbound = await client.post(
                BULK,
                headers=WRITE,
                json={"action": "delete", "ids": [first], "params": {"unbind": True}},
            )
            assert unbound.json()["results"] == [{"id": first, "ok": True, "error": None}]

            no_checker = await client.post(BULK, headers=WRITE, json={"action": "check", "ids": [second]})
            assert (no_checker.status_code, no_checker.json()["error"]["code"]) == (
                409,
                "proxy_checker_not_configured",
            )
            group_check = await client.post(f"{BASE}/proxies/groups/dc/check", headers=WRITE)
            assert (group_check.status_code, group_check.json()["error"]["code"]) == (
                409,
                "proxy_checker_not_configured",
            )


async def test_background_checks(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FAKE_TG]) as hub:
        space = await hub.spaces.ensure("visible")
        working, broken = await _proxies(space, 2)
        urls = {await space.proxies.url(UUID(proxy_id)): proxy_id for proxy_id in (working, broken)}
        gate = asyncio.Event()
        gate.set()
        calls: list[str] = []

        async def checker(url: str) -> bool:
            await gate.wait()
            calls.append(urls[url])
            return urls[url] == working

        async def finished(count: int) -> None:
            async def done() -> bool:
                return len(calls) >= count

            await _until(done)
            await asyncio.sleep(0.2)  # запись исходов после последнего вызова

        api = create_identity_api(hub=hub, auth=auth, include={"proxies"}, proxy_checker=checker)
        async with api_client(api) as client:
            queued = await client.post(
                BULK, headers=WRITE, json={"action": "check", "ids": [working, broken]}
            )
            assert queued.status_code == 200, queued.text
            assert queued.json() == {"results": [], "queued": 2}

            async def checked() -> bool:
                page = (await client.get(f"{BASE}/proxies", headers=READ)).json()["items"]
                return all(item["checked_at"] is not None for item in page)

            await _until(checked)
            statuses = {
                item["id"]: item["status"]
                for item in (await client.get(f"{BASE}/proxies", headers=READ)).json()["items"]
            }
            assert statuses == {working: "alive", broken: "quarantined"}

            group_url = f"{BASE}/proxies/groups/res/check"
            await assert_errors(client, "POST", group_url, write=True)
            assert (await client.post(f"{BASE}/proxies/groups/none/check", headers=WRITE)).status_code == 404
            gate.clear()
            started = await client.post(group_url, headers=WRITE)
            assert (started.status_code, started.json()) == (202, {"queued": 2})
            again = await client.post(group_url, headers=WRITE)
            assert (again.status_code, again.json()["error"]["code"]) == (409, "proxy_check_running")
            gate.set()
            await finished(4)
            # Проверка группы закончилась: следующую можно начать.
            assert (await client.post(group_url, headers=WRITE)).status_code == 202
            await finished(6)
            assert (await space.proxies.get(UUID(broken))).status == "quarantined"


async def test_single_delete_move_accounts_and_places(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FAKE_TG]) as hub:
        space = await hub.spaces.ensure("visible")
        proxy, other = await _proxies(space, 2)
        accounts = [await _account(space, ref) for ref in ("+1", "+2")]
        for identity in accounts:
            await space.proxies.rebind(identity, UUID(proxy), reason="начало", actor="test")
        async with api_client(create_identity_api(hub=hub, auth=auth, include={"proxies"})) as client:
            accounts_url = f"{BASE}/proxies/{proxy}/accounts"
            await assert_errors(client, "GET", accounts_url, invalid={"params": {"limit": 0}})
            page = await client.get(accounts_url, headers=READ, params={"limit": 1})
            assert page.status_code == 200, page.text
            assert page.json()["total"] == 2 and len(page.json()["rows"]) == 1
            rest = await client.get(accounts_url, headers=READ, params={"cursor": page.json()["next_cursor"]})
            seen = {page.json()["rows"][0]["id"], rest.json()["rows"][0]["id"]}
            assert seen == {str(identity) for identity in accounts}
            empty = await client.get(f"{BASE}/proxies/{other}/accounts", headers=READ)
            assert empty.json()["rows"] == [] and empty.json()["total"] == 0
            assert (await client.get(f"{BASE}/proxies/{uuid4()}/accounts", headers=READ)).status_code == 404

            move_url = f"{BASE}/proxies/{other}/move"
            await assert_errors(
                client, "POST", move_url, write=True, json={"group": "dc"}, invalid={"json": {"group": ""}}
            )
            moved = await client.post(move_url, headers=WRITE, json={"group": "dc"})
            assert moved.status_code == 200, moved.text
            assert moved.json()["proxy"]["group"] == "dc"
            missing = await client.post(f"{BASE}/proxies/{uuid4()}/move", headers=WRITE, json={"group": "dc"})
            assert missing.status_code == 404

            delete_url = f"{BASE}/proxies/{proxy}"
            await assert_errors(client, "DELETE", f"{BASE}/proxies/{other}", write=True)
            refused = await client.delete(delete_url, headers=WRITE)
            assert refused.status_code == 422, refused.text
            removed = await client.delete(delete_url, headers=WRITE, params={"unbind": "true"})
            assert (removed.status_code, removed.json()) == (200, {"id": proxy, "unbound": 2})
            assert (await client.delete(delete_url, headers=WRITE)).status_code == 404

            places_url = f"{BASE}/proxies/groups/dc/places"
            await assert_errors(
                client,
                "POST",
                places_url,
                write=True,
                json={"capacity_accounting": "bindings", "reason": "r"},
                invalid={"json": {"reason": "r", "wait": 61}},
            )
            lease = await space.pools.define("p", service="fake_tg").acquire(among=[accounts[0]])
            busy = await client.post(places_url, headers=WRITE, json={"reason": "строгий учёт"})
            assert busy.status_code == 422 and "drain" in busy.json()["error"]["message"], busy.text
            await lease.release()
            strict = await client.post(places_url, headers=WRITE, json={"reason": "строгий учёт", "wait": 1})
            assert strict.status_code == 200, strict.text
            assert strict.json()["capacity_accounting"] == "allocations"


async def test_account_proxy_commands(api_client, account_backend):
    async with IdentityHub(**account_backend, services=[FAKE_TG]) as hub:
        space = await hub.spaces.ensure("visible")
        await space.proxies.save_rules(
            "fake_tg",
            ProxyRules(groups=("g",), assignment=ProxyAssignmentRule(mode="one_to_one")),
            revision=0,
            actor="test",
        )
        spare, extra = await _proxies(space, 2, group="g")
        first, second, third = [await _account(space, ref) for ref in ("+1", "+2", "+3")]
        api = create_identity_api(hub=hub, auth=auth, include={"accounts", "proxies"})
        async with api_client(api) as client:
            command_url = f"{BASE}/accounts/{first}/commands"
            assign = {"action": "assign_proxy", "params": {"reason": "кнопка"}}
            await assert_errors(
                client,
                "POST",
                command_url,
                write=True,
                json=assign,
                invalid={"json": {"action": "assign_proxy", "params": {}}},
            )
            stale = await client.post(command_url, headers=WRITE, json=assign | {"revision": 1})
            assert stale.status_code == 422, stale.text
            by_rules = await client.post(command_url, headers=WRITE, json=assign)
            assert by_rules.status_code == 200, by_rules.text
            accounts = await client.get(f"{BASE}/proxies/{spare}/accounts", headers=READ)
            taken, free = (spare, extra) if accounts.json()["total"] == 1 else (extra, spare)
            explicit = {"action": "assign_proxy", "params": {"reason": "сюда", "proxy_id": free}}
            moved = await client.post(f"{BASE}/accounts/{second}/commands", headers=WRITE, json=explicit)
            assert moved.status_code == 200, moved.text
            assert (await client.get(f"{BASE}/proxies/{taken}/accounts", headers=READ)).json()["total"] == 1
            # Оба прокси заняты по одному аккаунту сервиса, правило «один на прокси».
            no_place = await client.post(f"{BASE}/accounts/{third}/commands", headers=WRITE, json=assign)
            assert (no_place.status_code, no_place.json()["error"]["code"]) == (409, "no_resource_available")

            unbind = {"action": "unbind_proxy", "params": {"reason": "смена"}}
            bulk = await client.post(
                f"{BASE}/accounts/bulk", headers=WRITE, json=unbind | {"ids": [str(first), str(second)]}
            )
            assert bulk.status_code == 200, bulk.text
            assert all(row["ok"] for row in bulk.json()["results"])
            for proxy_id in (spare, extra):
                assert (await client.get(f"{BASE}/proxies/{proxy_id}/accounts", headers=READ)).json()[
                    "total"
                ] == 0

            assigned = await client.post(
                f"{BASE}/accounts/bulk",
                headers=WRITE,
                json=assign | {"ids": [str(first), str(second), str(third)]},
            )
            outcome = [row["ok"] for row in assigned.json()["results"]]
            assert sorted(outcome) == [False, True, True], assigned.text
            rebind = await client.post(
                f"{BASE}/accounts/bulk",
                headers=WRITE,
                json={
                    "action": "assign_proxy",
                    "params": {"reason": "сюда", "proxy_id": str(uuid4())},
                    "ids": [str(first)],
                },
            )
            assert rebind.json()["results"][0]["error"]["code"] == "not_found"
