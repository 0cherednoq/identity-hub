"""Приложение с собственной ручкой и общим входом для обоих API."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from litestar import Litestar, Request, asgi, get
from litestar.exceptions import NotAuthorizedException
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


def auth(request: Request[Any, Any, Any]) -> Principal | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer":
        return TOKENS.get(token.strip())
    return None


@get("/api/hello", sync_to_thread=False)
def hello(request: Request[Any, Any, Any]) -> dict[str, str]:
    principal = auth(request)
    if principal is None:
        raise NotAuthorizedException()
    return {"message": f"Привет, {principal.name}!"}


def create_app() -> Litestar:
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
    async def run_hub(_app: Litestar) -> AsyncIterator[None]:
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

    identity_api = create_identity_api(hub=hub, auth=auth)
    mount = asgi("/api/identity", is_mount=True, copy_scope=True)(identity_api.__call__)
    return Litestar([hello, mount], lifespan=[run_hub])
