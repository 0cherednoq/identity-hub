"""HTTP-раздел видов: итоговый вид, личный и общий, сброс части, права."""

from typing import Annotated
from uuid import uuid4

import pytest
from pydantic import BaseModel
from tests.fixtures.services import TgProfile

from identity_hub import DataField, IdentityHub, Service
from identity_hub.web import Principal, create_identity_api

READER = {"x-user": "reader"}
WRITER = {"x-user": "writer"}
ADMIN = {"x-user": "admin"}


class _Wallet(BaseModel):
    coins: Annotated[int, DataField("Монеты", unit="шт.", aggregate={"sum"}, history=True)] = 0


def auth(request):
    return {
        "reader": Principal("Анна"),
        "other": Principal("Борис"),
        # write без доступа ко всем пространствам: общий вид менять нельзя.
        "writer": Principal("Писатель", frozenset({"read", "write"}), frozenset({"visible"})),
        "admin": Principal("Админ", frozenset({"read", "write"})),
        "nobody": Principal("Никто", frozenset()),
    }.get(request.headers.get("x-user"))


def _service() -> Service:
    return Service(
        name=f"views_{uuid4().hex[:12]}", title="Ферма", profile=TgProfile, data={"wallet": _Wallet}
    )


async def test_view_personal_shared_code_and_reset(api_client, account_backend):
    service = _service()
    code = {service.name: {"card": [{"title": "Кошелёк", "fields": ["data.wallet.coins"]}]}}
    async with IdentityHub(**account_backend, services=[service]) as hub:
        app = create_identity_api(hub=hub, auth=auth, include={"views"}, views=code)
        url = f"/v1/services/{service.name}/view"
        async with api_client(app) as client:
            for method in ("GET", "PUT", "DELETE"):
                body = {"revision": 0, "sort": {"field": "standing"}} if method == "PUT" else None
                assert (await client.request(method, url, json=body)).status_code == 401
                denied = await client.request(method, url, headers={"x-user": "nobody"}, json=body)
                assert denied.status_code == 403
            missing = await client.get("/v1/services/missing/view", headers=READER)
            assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"

            initial = await client.get(url, headers=READER)
            assert initial.status_code == 200, initial.text
            body = initial.json()
            assert body["sources"] == {
                "columns": "auto",
                "filters": "auto",
                "sort": "auto",
                "card": "code",
                "widgets": "auto",
            }
            assert body["card"] == [{"title": "Кошелёк", "fields": ["data.wallet.coins"]}]
            assert body["widgets"] == [{"type": "total", "field": "data.wallet.coins", "aggregate": "sum"}]
            assert body["sort"] == {"field": "created_at", "desc": True}
            assert body["warnings"] == []
            assert (
                body["shared"] == body["personal"] == {"revision": 0, "updated_by": None, "updated_at": None}
            )
            fields = {field["key"]: field for field in body["fields"]}
            assert (fields["data.wallet.coins"]["title"], fields["data.wallet.coins"]["kind"]) == (
                "Монеты",
                "integer",
            )

            # Личный вид — настройка пользователя: хватает права read.
            columns = {"revision": 0, "columns": [{"field": "external_ref"}, {"field": "profile.country"}]}
            saved = await client.put(url, headers=READER, json=columns)
            assert saved.status_code == 200, saved.text
            assert saved.json()["sources"]["columns"] == "personal"
            assert saved.json()["personal"]["revision"] == 1
            assert saved.json()["personal"]["updated_by"] == "Анна"
            assert {item["key"] for item in saved.json()["warnings"]} >= {"profile.first_name"}
            stale = await client.put(url, headers=READER, json=columns)
            assert stale.status_code == 409 and stale.json()["error"]["code"] == "concurrent_modification"
            other = (await client.get(url, headers={"x-user": "other"})).json()
            assert other["sources"]["columns"] == "auto" and other["personal"]["revision"] == 0

            unknown = await client.put(
                url, headers=READER, json={"revision": 1, "columns": [{"field": "profile.gone"}]}
            )
            assert unknown.status_code == 422 and "profile.gone" in unknown.json()["error"]["message"]
            for invalid in ({"columns": []}, {"revision": -1}, {"revision": 1, "rows": []}):
                response = await client.put(url, headers=READER, json=invalid)
                assert response.status_code == 422, response.text
            bad_scope = await client.put(url, headers=READER, params={"scope": "all"}, json=columns)
            assert bad_scope.status_code == 422, bad_scope.text

            # Общий вид действует во всех пространствах: нужны write и доступ ко всем пространствам.
            shared_body = {"revision": 0, "filters": [{"tab": "Состояние", "blocks": ["auth", "standing"]}]}
            shared = {"scope": "shared"}
            for headers in (READER, WRITER):
                denied = await client.put(url, headers=headers, params=shared, json=shared_body)
                assert denied.status_code == 403
                denied = await client.delete(url, headers=headers, params=shared)
                assert denied.status_code == 403
            saved = await client.put(url, headers=ADMIN, params=shared, json=shared_body)
            assert saved.status_code == 200, saved.text
            assert saved.json()["shared"]["revision"] == 1 and saved.json()["sources"]["filters"] == "shared"
            reader_view = (await client.get(url, headers=READER)).json()
            assert reader_view["filters"] == [{"tab": "Состояние", "blocks": ["auth", "standing"]}]
            assert reader_view["sources"]["columns"] == "personal"

            reset = await client.delete(url, headers=READER, params={"part": "columns"})
            assert reset.status_code == 200, reset.text
            assert reset.json()["sources"]["columns"] == "auto" and reset.json()["personal"]["revision"] == 2
            stale = await client.delete(url, headers=ADMIN, params=shared | {"revision": 0})
            assert stale.status_code == 409
            assert (await client.delete(url, headers=READER, params={"part": "rows"})).status_code == 422
            cleared = await client.delete(url, headers=ADMIN, params=shared | {"revision": 1})
            assert cleared.status_code == 200, cleared.text
            assert (
                cleared.json()["sources"]["filters"] == "auto" and cleared.json()["shared"]["revision"] == 2
            )


def test_code_views_are_checked_on_creation():
    from identity_hub.testing import MemoryStore

    hub = IdentityHub(store=MemoryStore())
    with pytest.raises(ValueError, match="farm"):
        create_identity_api(hub=hub, auth=auth, views={"farm": {"columns": [{"name": "x"}]}})
