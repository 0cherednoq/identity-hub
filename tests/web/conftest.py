"""Один HTTP-контракт для трёх способов подключения приложения."""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from litestar import Litestar, Request, asgi, get
from litestar.exceptions import NotAuthorizedException
from litestar.types import Receive, Scope, Send
from tests._backends import selected_backends

from identity_hub.testing import MemoryStore

ClientFactory = Callable[[Litestar], AbstractAsyncContextManager[AsyncClient]]


@pytest.fixture(params=["standalone", "litestar", "starlette"])
def api_client(request: pytest.FixtureRequest) -> ClientFactory:
    """Клиент с базовым адресом API независимо от адреса подключения."""
    mode = request.param

    @asynccontextmanager
    async def client(api: Litestar) -> AsyncIterator[AsyncClient]:
        prefix = ""
        app = api
        owner = api
        if mode != "standalone":

            @get("/project")
            async def project(request: Request[Any, Any, Any]) -> dict[str, str]:
                if request.headers.get("x-project-token") != "project-key":
                    raise NotAuthorizedException()
                return {"owner": "project"}

            if mode == "litestar":
                prefix = "/internal/accounts"
                mount = asgi(prefix, is_mount=True, copy_scope=True)(api.__call__)
                app = Litestar([project, mount], logging_config=None)
                owner = app
            else:
                prefix = "/tools/identity"
                parent = Litestar([project], logging_config=None)
                owner = parent

                async def starlette_mount(scope: Scope, receive: Receive, send: Send) -> None:
                    # Mount дописывает префикс в root_path, сохраняя полный path.
                    root_path = scope.get("root_path", "")
                    mounted_at = root_path + prefix
                    if scope["type"] == "http" and scope["path"].startswith(mounted_at + "/"):
                        await api({**scope, "root_path": mounted_at}, receive, send)
                    else:
                        await parent(scope, receive, send)

                app = starlette_mount

        # Запросы и фикстуры PostgreSQL работают в одном цикле asyncio.
        async with (
            owner.lifespan(),
            AsyncClient(
                transport=ASGITransport(app),
                base_url=f"http://testserver.local{prefix}/",
            ) as http,
        ):
            yield http

    return client


@pytest.fixture(
    params=[
        pytest.param(backend, marks=pytest.mark.pg) if backend == "postgres" else backend
        for backend in selected_backends()
    ]
)
def account_backend(request):
    if request.param == "postgres":
        return {"sessionmaker": request.getfixturevalue("sessionmaker")}
    return {"store": MemoryStore()}
