"""Один HTTP-контракт для трёх способов подключения приложения."""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI, Header, HTTPException
from httpx import ASGITransport, AsyncClient
from litestar import Litestar, Request, asgi, get
from litestar.exceptions import NotAuthorizedException
from tests._backends import selected_backends

from identity_hub.testing import MemoryStore

ClientFactory = Callable[[Litestar], AbstractAsyncContextManager[AsyncClient]]


def _litestar_project(api: Litestar, prefix: str) -> Litestar:
    """Приложение Litestar со своей ручкой и API Identity Hub по адресу prefix."""

    @get("/project")
    async def project(request: Request[Any, Any, Any]) -> dict[str, str]:
        if request.headers.get("x-project-token") != "project-key":
            raise NotAuthorizedException()
        return {"owner": "project"}

    mount = asgi(prefix, is_mount=True, copy_scope=True)(api.__call__)
    return Litestar([project, mount], logging_config=None)


def _fastapi_project(api: Litestar, prefix: str) -> FastAPI:
    """Приложение FastAPI со своей ручкой и API Identity Hub по адресу prefix."""
    app = FastAPI(openapi_url="/schema/openapi.json", docs_url=None, redoc_url=None)

    @app.get("/project")
    async def project(x_project_token: str | None = Header(default=None)) -> dict[str, str]:
        if x_project_token != "project-key":
            raise HTTPException(status_code=401)
        return {"owner": "project"}

    app.mount(prefix, api)
    return app


@pytest.fixture(params=["standalone", "litestar", "fastapi"])
def api_client(request: pytest.FixtureRequest) -> ClientFactory:
    """Клиент с базовым адресом API независимо от адреса подключения."""
    mode = request.param

    @asynccontextmanager
    async def client(api: Litestar) -> AsyncIterator[AsyncClient]:
        prefix = ""
        app: Any = api
        lifespan: AbstractAsyncContextManager[Any] = api.lifespan()
        if mode == "litestar":
            prefix = "/internal/accounts"
            app = _litestar_project(api, prefix)
            lifespan = app.lifespan()
        elif mode == "fastapi":
            prefix = "/tools/identity"
            app = _fastapi_project(api, prefix)
            # FastAPI не запускает подключённые приложения, поэтому жизненный цикл только проекта.
            lifespan = app.router.lifespan_context(app)

        # Запросы и фикстуры PostgreSQL работают в одном цикле asyncio.
        async with (
            lifespan,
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
