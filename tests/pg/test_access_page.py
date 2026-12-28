"""Запросы страницы доступов на PostgreSQL."""

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from identity_hub import IdentityCreate, SpaceHandle

pytestmark = pytest.mark.pg


async def test_access_page_has_two_selects_and_projects_cookie_count(
    db: AsyncEngine, space: SpaceHandle
) -> None:
    identities = [
        await space.identities.create(
            IdentityCreate(service="fake_tg", external_ref=str(n), session={"auth_key": "x" * 16_000}),
            actor="test",
        )
        for n in range(8)
    ]
    statements: list[str] = []

    def collect(_conn, _cursor, statement, _params, _context, _executemany) -> None:
        if "ih_credentials" in statement or "ih_sessions" in statement:
            statements.append(statement)

    event.listen(db.sync_engine, "before_cursor_execute", collect)
    try:
        for size in (1, len(identities)):
            statements.clear()
            page = await space.secrets.access_page([identity.id for identity in identities[:size]])
            assert len(page) == size
            credentials, sessions = statements
            assert "ih_credentials" in credentials
            assert "jsonb_array_length" in sessions and "ih_sessions.payload AS payload" not in sessions
    finally:
        event.remove(db.sync_engine, "before_cursor_execute", collect)
