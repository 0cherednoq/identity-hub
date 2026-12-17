"""Общие проверки доступа новых разделов."""

from httpx import AsyncClient

from identity_hub.web import Principal

READ = {"x-user": "reader"}
WRITE = {"x-user": "writer"}


def auth(request):
    permissions = {
        "reader": {"read"},
        "writer": {"write"},
        "admin": {"read", "write"},
    }.get(request.headers.get("x-user"))
    if permissions is None:
        return None
    return Principal("Оператор", frozenset(permissions), frozenset({"visible", "missing", "*"}))


async def assert_errors(client: AsyncClient, method, url, *, write=False, invalid=None, **kwargs):
    """Проверить доступ, область, отсутствие ресурса и параметры там, где они есть."""
    allowed, denied = (WRITE, READ) if write else (READ, WRITE)
    cases = [(url, {}, 401, kwargs), (url, denied, 403, kwargs)]
    if "/visible/" in url:
        cases.extend(
            [
                (url.replace("/visible/", "/hidden/"), allowed, 403, kwargs),
                (url.replace("/visible/", "/missing/"), allowed, 404, kwargs),
            ]
        )
    if invalid is not None:
        cases.append((url, allowed, 422, kwargs | invalid))
    for path, headers, status, options in cases:
        response = await client.request(method, path, headers=headers, **options)
        assert response.status_code == status, response.text
        assert set(response.json()["error"]) == {"code", "message", "details"}
