"""Один запрос подсчёта и изоляция тайм-аута PostgreSQL."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import event, func, text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.sql import Select

from identity_hub import AccountFacets, IdentityCreate, SpaceHandle
from identity_hub.postgres.store import PgTx
from identity_hub.store.facets import FacetFilters

pytestmark = pytest.mark.pg


async def _seed(space: SpaceHandle) -> None:
    await space.identities.create(IdentityCreate(service="fake_tg", external_ref="facets"), actor="test")


async def test_all_requested_blocks_share_one_read_only_query(space: SpaceHandle, db: AsyncEngine) -> None:
    await _seed(space)
    statements: list[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement)

    event.listen(db.sync_engine, "before_cursor_execute", capture)
    try:
        result = await space.admin.account_facets(
            blocks=[
                "lifecycle",
                "standing",
                "auth",
                "availability",
                "proxy",
                "leased",
                "has_override",
                "proxy_country",
            ]
        )
        assert result.blocks is not None and result.total == 1 and len(result.blocks) == 8
        assert result.blocks["proxy_country"] == {"none": 1}
        assert statements[:2] == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = 2000"]
        assert statements[2] == "SET LOCAL jit = off"
        queries = [sql for sql in statements if sql.startswith("SELECT") and "set_config" not in sql]
        assert len(queries) == 1
        assert "FILTER (WHERE" in queries[0]
        assert queries[0].count("EXISTS (SELECT") == 2
        assert "LEFT OUTER JOIN" in queries[0]
        assert "OFFSET" in queries[0]
        statements.clear()

        result = await space.admin.account_facets(blocks=["auth"])
        assert result.blocks is not None and set(result.blocks) == {"auth"}
        query = next(sql for sql in statements if "account_total" in sql)
        assert "ih_proxy" not in query and "ih_leases" not in query and "ih_region_states" not in query
    finally:
        event.remove(db.sync_engine, "before_cursor_execute", capture)


@pytest.mark.parametrize("slow_total", [False, True])
async def test_facet_timeout_preserves_list_and_attempts_total(
    space: SpaceHandle, db: AsyncEngine, monkeypatch: pytest.MonkeyPatch, slow_total: bool
) -> None:
    await _seed(space)
    original = PgTx._account_facets_statement

    def slow_statement(self: PgTx, facets: FacetFilters) -> Select[Any]:
        query = original(self, facets)
        if facets.choices or slow_total:
            query = query.add_columns(func.pg_sleep(0.5))
        return query

    monkeypatch.setattr(PgTx, "_account_facets_statement", slow_statement)
    result = await space.admin.account_facets("facets", blocks=["auth"], timeout=0.05)
    assert result == AccountFacets(0 if slow_total else 1, None, True)
    assert (await space.admin.account_page("facets")).total == 1
    async with db.connect() as conn:
        assert (await conn.execute(text("SHOW statement_timeout"))).scalar_one() == "0"
        assert (await conn.execute(text("SHOW transaction_read_only"))).scalar_one() == "off"
