"""Настройки и проекция списка на обоих хранилищах."""

from datetime import timedelta

import pytest
from pydantic import BaseModel

from identity_hub import (
    IdentityCreate,
    IdentityHub,
    NotFound,
    OperationRule,
    Quota,
    RuntimeServiceCreate,
    RuntimeServiceDefinition,
    Service,
    SpaceHandle,
)
from identity_hub.domain.query import SearchQuery
from identity_hub.domain.verification import VerificationTier
from identity_hub.errors import ValidationFailed
from identity_hub.read.search import AccountSearchOptions
from identity_hub.testing import MemoryStore

pytestmark = pytest.mark.conformance


class _ListConfig(BaseModel):
    quota_limit: int


class _ListTemplate:
    name = "account-list/v1"
    config_schema = _ListConfig

    def build(self, definition: RuntimeServiceDefinition) -> Service:
        config = self.config_schema.model_validate(definition.config)
        return Service(
            name=definition.name,
            title=definition.title,
            tiers=(VerificationTier("basic", frozenset()),),
            operations={"send": OperationRule(quotas=(Quota(config.quota_limit, timedelta(hours=1)),))},
        )


async def test_account_page_reads_runtime_definitions_once_per_service(backend_sessionmaker, monkeypatch):
    store = MemoryStore() if backend_sessionmaker is None else None
    async with (
        IdentityHub(backend_sessionmaker, store=store, service_templates=[_ListTemplate()]) as writer,
        IdentityHub(backend_sessionmaker, store=store, service_templates=[_ListTemplate()]) as reader,
    ):
        space = await writer.spaces.ensure("runtime-list")
        definitions = {}
        for name, limit in (("runtime_alpha", 3), ("runtime_beta", 7), ("runtime_gamma", 9)):
            definitions[name] = await writer.service_definitions.create(
                RuntimeServiceCreate(
                    name=name,
                    title=name,
                    url=None,
                    template=_ListTemplate.name,
                    config={"quota_limit": limit},
                ),
                actor="тест",
            )
            with pytest.raises(NotFound):
                reader.service(name)

        for ref, name in (
            ("01", "runtime_alpha"),
            ("02", "runtime_alpha"),
            ("03", "runtime_beta"),
            ("04", "runtime_gamma"),
        ):
            await space.identities.create(IdentityCreate(service=name, external_ref=ref), actor="тест")
        await writer.service_definitions.disable(
            "runtime_beta", expected_revision=definitions["runtime_beta"].revision, actor="тест"
        )

        lookups = []
        get_definition = reader._store.get_service_definition
        missing = set()

        async def record_lookup(name):
            lookups.append(name)
            return None if name in missing else await get_definition(name)

        monkeypatch.setattr(reader._store, "get_service_definition", record_lookup)
        read_space = reader.space("runtime-list")
        options = AccountSearchOptions(sort_by="external_ref", sort_desc=False, quota_kind="send")
        page = await read_space.admin.account_page(options=options, limit=3)
        assert [item.external_ref for item in page.items] == ["01", "02", "03"]
        assert page.next_cursor is not None
        assert [(item.verification_tier, item.verification_tier_rank) for item in page.items] == [
            ("basic", 0),
            ("basic", 0),
            ("basic", 0),
        ]
        assert [[(quota.kind, quota.limit) for quota in item.quotas] for item in page.items] == [
            [("send", 3)],
            [("send", 3)],
            [("send", 7)],
        ]
        assert sorted(lookups) == ["runtime_alpha", "runtime_beta"]

        missing.add("runtime_alpha")
        lookups.clear()
        page = await read_space.admin.account_page(options=options, limit=3)
        assert [item.verification_tier for item in page.items] == [None, None, "basic"]
        assert [item.verification_tier_rank for item in page.items] == [None, None, 0]
        assert [len(item.quotas) for item in page.items] == [0, 0, 1]
        assert sorted(lookups) == ["runtime_alpha", "runtime_beta"]


async def test_account_view_and_projection(space: SpaceHandle) -> None:
    identity = await space.identities.create(
        IdentityCreate(service="fake_tg", external_ref="projection", note="Заметка"),
        actor="тест",
    )
    view = await space.admin.account_view_options("fake_tg")
    assert view.blocks["auth"]
    assert not view.blocks["attention"]
    assert "external_ref" in view.default_columns
    assert "proxy" not in view.default_blocks
    assert all(field.source != "data" for field in view.columns)
    query = SearchQuery(services=frozenset({"fake_tg"}))
    page = await space.admin.account_projection(query, columns=("note", "external_ref"))
    assert page.rows == (
        {
            "id": identity.id,
            "revision": identity.revision,
            "note": "Заметка",
            "external_ref": "projection",
        },
    )
    with pytest.raises(ValidationFailed, match="неизвестные колонки"):
        await space.admin.account_projection(query, columns=("data.extra",))


async def test_account_selection_requires_complete_snapshot(space: SpaceHandle) -> None:
    for ref in ("selection-first", "selection-second"):
        await space.identities.create(IdentityCreate(service="fake_tg", external_ref=ref), actor="тест")
    partial = await space.admin.selection_snapshot("selection-", limit=1)
    assert partial.truncated and len(partial.entries) == 1
    with pytest.raises(ValidationFailed, match="больше 1 аккаунтов"):
        await space.admin.selection_snapshot("selection-", limit=1, require_complete=True)
