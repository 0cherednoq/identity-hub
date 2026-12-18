"""Приложение FastAPI с собственной ручкой и общим входом для обоих API."""

import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException
from fastapi import Request as FastAPIRequest
from litestar import Request as IdentityRequest
from pydantic import BaseModel
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from identity_hub import IdentityCreate, IdentityHub, Service
from identity_hub.testing import MemoryStore
from identity_hub.web import Principal, create_identity_api

SPACE = "demo"
TOKENS = {
    "demo-reader": Principal("reader", permissions=frozenset({"read"}), spaces=frozenset({SPACE})),
    "demo-editor": Principal("editor", permissions=frozenset({"read", "write"}), spaces=frozenset({SPACE})),
}


class MailboxProfile(BaseModel):
    score: int


MAILBOX = Service(name="mailbox", title="Почтовые ящики", profile=MailboxProfile)


def principal_from(headers: Mapping[str, str]) -> Principal | None:
    """Найти пользователя по заголовку Authorization: Bearer <токен>."""
    scheme, _, token = headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer":
        return TOKENS.get(token.strip())
    return None


def auth(request: IdentityRequest[Any, Any, Any]) -> Principal | None:
    """Вход для ручек Identity Hub. Depends из FastAPI на них не действует."""
    return principal_from(request.headers)


def current_principal(request: FastAPIRequest) -> Principal:
    """Вход для ручек проекта через Depends."""
    principal = principal_from(request.headers)
    if principal is None:
        raise HTTPException(status_code=401, detail="Требуется вход")
    return principal


def create_app() -> FastAPI:
    """Собрать приложение, которое запускает и закрывает хаб."""
    database_url = os.environ.get("DATABASE_URL")
    engine = None
    if database_url:
        url = make_url(database_url)
        if url.drivername in {"postgres", "postgresql"}:
            url = url.set(drivername="postgresql+asyncpg")
        engine = create_async_engine(url)
        hub = IdentityHub(
            async_sessionmaker(engine, expire_on_commit=False), services=[MAILBOX], migrate="auto"
        )
    else:
        hub = IdentityHub(store=MemoryStore(), services=[MAILBOX])

    @asynccontextmanager
    async def run_hub(_app: FastAPI) -> AsyncIterator[None]:
        # FastAPI не запускает подключённые приложения, поэтому хаб запускает проект.
        try:
            async with hub:
                space = await hub.spaces.ensure(SPACE, "Демонстрация")
                if not await space.identities.count():
                    await space.identities.create_many(
                        [
                            IdentityCreate(
                                service=MAILBOX,
                                external_ref=f"mailbox-{number}",
                                profile={"score": score},
                            )
                            for number, score in enumerate((10, 20, 30), start=1)
                        ],
                        on_conflict="skip",
                        actor="example",
                    )
                yield
        finally:
            if engine is not None:
                await engine.dispose()

    app = FastAPI(title="Пример проекта", lifespan=run_hub)

    @app.get("/api/hello")
    def hello(principal: Annotated[Principal, Depends(current_principal)]) -> dict[str, str]:
        return {"message": f"Привет, {principal.name}!"}

    app.mount("/api/identity", create_identity_api(hub=hub, auth=auth))
    return app
