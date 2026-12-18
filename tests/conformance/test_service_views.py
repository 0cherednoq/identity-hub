"""BN6.1: сохранённый вид сервиса, общий и личный, и итоговый вид на обоих хранилищах."""

from __future__ import annotations

from typing import Annotated
from uuid import uuid4

import pytest
from pydantic import BaseModel

from identity_hub import (
    ConcurrentModification,
    DataField,
    IdentityHub,
    NotFound,
    Service,
    ValidationFailed,
    ViewConfig,
    ViewWarning,
)
from identity_hub.testing import MemoryStore

pytestmark = pytest.mark.conformance


class _Profile(BaseModel):
    country: str | None = None
    level: int | None = None


class _Wallet(BaseModel):
    coins: Annotated[int, DataField("Монеты", aggregate={"sum", "max"}, history=True)] = 0
    note: str | None = None


class _WalletV2(BaseModel):
    coins: Annotated[int, DataField("Монеты", aggregate={"max"})] = 0


def _service(name: str, wallet: type[BaseModel] = _Wallet, profile: type[BaseModel] = _Profile) -> Service:
    return Service(
        name=name,
        title="Ферма",
        profile=profile,
        data={"wallet": wallet},
        filterable_profile=frozenset({"country", "level"} & set(profile.model_fields)),
    )


def _hub(backend_sessionmaker, store, *services: Service) -> IdentityHub:
    return IdentityHub(backend_sessionmaker, store=store, services=services)


@pytest.fixture
def name() -> str:
    return f"views_{uuid4().hex[:12]}"


@pytest.fixture
def store(backend_sessionmaker):
    return MemoryStore() if backend_sessionmaker is None else None


async def test_auto_view_comes_from_service_description(backend_sessionmaker, store, name):
    async with _hub(backend_sessionmaker, store, _service(name)) as hub:
        view = await hub.views.resolve(name, owner="anna")

    assert dict(view.sources) == dict.fromkeys(("columns", "filters", "sort", "card", "widgets"), "auto")
    assert view.warnings == ()
    view_columns = [column.field for column in view.config.columns or ()]
    assert view_columns[:5] == ["external_ref", "lifecycle", "standing", "auth", "availability"]
    assert "profile.country" in view_columns
    assert view.config.filters is not None and "proxy" not in view.config.filters[0].blocks
    assert view.config.sort is not None and (view.config.sort.field, view.config.sort.desc) == (
        "created_at",
        True,
    )
    assert [(card.title, card.fields) for card in view.config.card or ()] == [
        ("Профиль", ("profile.country", "profile.level")),
        ("wallet", ("data.wallet.coins", "data.wallet.note")),
    ]
    assert [widget.model_dump() for widget in view.config.widgets or ()] == [
        {"type": "total", "field": "data.wallet.coins", "aggregate": "sum"}
    ]
    assert {field.key for field in view.fields} >= {"external_ref", "data.wallet.coins", "created_at"}
    assert view.shared.revision == 0 and view.personal is not None and view.personal.revision == 0


async def test_parts_resolve_separately_personal_shared_code_auto(backend_sessionmaker, store, name):
    code = {
        "card": [{"title": "Кошелёк", "fields": ["data.wallet.coins"]}],
        "sort": {"field": "external_ref"},
    }
    async with _hub(backend_sessionmaker, store, _service(name)) as hub:
        shared = await hub.views.save(
            name,
            {
                "columns": [{"field": "external_ref"}, {"field": "profile.country", "display": "flag"}],
                "filters": [{"tab": "Состояние", "blocks": ["auth", "standing"]}],
            },
            revision=0,
            actor="admin",
        )
        assert (shared.revision, shared.owner, shared.updated_by) == (1, None, "admin")
        personal = await hub.views.save(
            name,
            ViewConfig.model_validate({"columns": [{"field": "standing"}]}),
            revision=0,
            actor="anna",
            owner="anna",
        )
        assert (personal.revision, personal.owner) == (1, "anna")

        view = await hub.views.resolve(name, owner="anna", code=code)
        assert dict(view.sources) == {
            "columns": "personal",
            "filters": "shared",
            "sort": "code",
            "card": "code",
            "widgets": "auto",
        }
        # Части не смешиваются: личные колонки целиком заменяют общие.
        assert [column.field for column in view.config.columns or ()] == ["standing"]
        assert view.config.filters is not None and view.config.filters[0].blocks == ("auth", "standing")
        assert view.personal is not None and view.personal.revision == 1 and view.shared.revision == 1

        other = await hub.views.resolve(name, owner="boris")
        assert other.sources["columns"] == "shared" and other.sources["sort"] == "auto"
        assert [column.display for column in other.config.columns or ()] == [None, "flag"]
        assert (await hub.views.resolve(name)).personal is None


async def test_save_merges_parts_and_checks_revision(backend_sessionmaker, store, name):
    async with _hub(backend_sessionmaker, store, _service(name)) as hub:
        await hub.views.save(name, {"sort": {"field": "external_ref"}}, revision=0, actor="admin")
        saved = await hub.views.save(
            name, {"widgets": [{"type": "series", "field": "data.wallet.coins"}]}, revision=1, actor="admin"
        )
        assert saved.config.to_json() == {
            "sort": {"field": "external_ref", "desc": False},
            "widgets": [{"type": "series", "field": "data.wallet.coins", "mode": "increase", "days": 30}],
        }
        assert await hub.views.get(name) == saved
        with pytest.raises(ConcurrentModification):
            await hub.views.save(name, {"sort": {"field": "standing"}}, revision=1, actor="admin")
        with pytest.raises(ConcurrentModification):
            await hub.views.save(name, {"sort": {"field": "standing"}}, revision=0, actor="admin")
        with pytest.raises(ValidationFailed):
            await hub.views.save(name, {}, revision=2, actor="admin")
        with pytest.raises(ValidationFailed):
            await hub.views.save(name, {"sort": {"field": "standing"}}, revision=2, actor=" ")
        with pytest.raises(NotFound):
            await hub.views.save("missing_service", {"sort": {"field": "standing"}}, revision=0, actor="a")
        assert (await hub.views.get(name)).revision == 2


async def test_unknown_field_block_or_aggregate_cannot_be_saved(backend_sessionmaker, store, name):
    async with _hub(backend_sessionmaker, store, _service(name)) as hub:
        cases = [
            ({"columns": [{"field": "profile.missing"}]}, "columns: неизвестное поле profile.missing"),
            (
                {"columns": [{"field": "profile.level", "total": "sum"}]},
                "агрегат недоступен для поля profile.level",
            ),
            (
                {"filters": [{"blocks": ["proxy_country"]}]},
                "filters: неизвестный блок фильтров proxy_country",
            ),
            ({"sort": {"field": "tags"}}, "sort: нельзя сортировать по полю tags"),
            ({"sort": {"field": "profile.gone"}}, "sort: неизвестное поле profile.gone"),
            ({"card": [{"title": "К", "fields": ["data.wallet.lost"]}]}, "data.wallet.lost"),
            (
                {"widgets": [{"type": "total", "field": "data.wallet.coins", "aggregate": "avg"}]},
                "агрегат недоступен для поля data.wallet.coins",
            ),
            ({"widgets": [{"type": "series", "field": "data.wallet.note"}]}, "у поля нет истории"),
        ]
        for config, message in cases:
            with pytest.raises(ValidationFailed) as error:
                await hub.views.save(name, config, revision=0, actor="admin")
            assert message in str(error.value)
        with pytest.raises(ValidationFailed):
            await hub.views.save(
                name, {"columns": [{"field": "standing", "extra": 1}]}, revision=0, actor="a"
            )
        with pytest.raises(ValidationFailed):
            await hub.views.save(name, {"widgets": [{"type": "pie", "field": "x"}]}, revision=0, actor="a")
        assert (await hub.views.get(name)).revision == 0


async def test_reset_returns_part_to_next_source(backend_sessionmaker, store, name):
    async with _hub(backend_sessionmaker, store, _service(name)) as hub:
        await hub.views.save(name, {"columns": [{"field": "standing"}]}, revision=0, actor="admin")
        await hub.views.save(
            name,
            {"columns": [{"field": "auth"}], "sort": {"field": "auth"}},
            revision=0,
            actor="anna",
            owner="anna",
        )
        reset = await hub.views.reset(name, "columns", actor="anna", owner="anna")
        assert (reset.revision, reset.config.to_json()) == (2, {"sort": {"field": "auth", "desc": False}})
        view = await hub.views.resolve(name, owner="anna")
        assert (view.sources["columns"], view.sources["sort"]) == ("shared", "personal")
        with pytest.raises(ConcurrentModification):
            await hub.views.reset(name, actor="anna", owner="anna", revision=1)
        cleared = await hub.views.reset(name, actor="anna", owner="anna", revision=2)
        assert (cleared.revision, cleared.config.to_json()) == (3, {})
        assert (await hub.views.reset(name, "card", actor="admin")).revision == 1
        with pytest.raises(ValidationFailed):
            await hub.views.reset(name, "rows", actor="admin")  # type: ignore[arg-type]
        assert (await hub.views.resolve(name, owner="anna")).sources["columns"] == "shared"


async def test_changed_schema_reads_old_view_with_warnings(backend_sessionmaker, store, name):
    async with _hub(backend_sessionmaker, store, _service(name)) as hub:
        await hub.views.save(
            name,
            {
                "columns": [{"field": "external_ref"}, {"field": "profile.level"}],
                "filters": [{"tab": "Все", "blocks": ["auth", "standing"]}],
                "card": [{"title": "Кошелёк", "fields": ["data.wallet.coins", "data.wallet.note"]}],
                "widgets": [
                    {"type": "total", "field": "data.wallet.coins", "aggregate": "sum"},
                    {"type": "series", "field": "data.wallet.coins", "days": 7},
                    {"type": "total", "field": "data.wallet.coins", "aggregate": "max"},
                ],
                "sort": {"field": "profile.level", "desc": True},
            },
            revision=0,
            actor="admin",
        )

    class _ProfileV2(BaseModel):
        country: str | None = None
        city: str | None = None

    async with _hub(backend_sessionmaker, store, _service(name, _WalletV2, _ProfileV2)) as hub:
        saved = await hub.views.get(name)
        assert saved.revision == 1 and len(saved.config.columns or ()) == 2
        view = await hub.views.resolve(name)

    assert [column.field for column in view.config.columns or ()] == ["external_ref"]
    assert view.config.sort is None
    assert view.config.card is not None and view.config.card[0].fields == ("data.wallet.coins",)
    assert [widget.model_dump() for widget in view.config.widgets or ()] == [
        {"type": "total", "field": "data.wallet.coins", "aggregate": "max"}
    ]
    assert set(view.warnings) == {
        ViewWarning("columns", "field_missing", "profile.level"),
        ViewWarning("sort", "field_missing", "profile.level"),
        ViewWarning("card", "field_missing", "data.wallet.note"),
        ViewWarning("widgets", "aggregate_forbidden", "data.wallet.coins", "sum"),
        ViewWarning("widgets", "history_missing", "data.wallet.coins"),
        ViewWarning("columns", "field_new", "profile.country"),
        ViewWarning("columns", "field_new", "profile.city"),
    }
    assert {field.key for field in view.fields} == {
        "external_ref",
        "data.wallet.coins",
        "profile.country",
        "profile.city",
    }


async def test_code_view_is_checked_on_read(backend_sessionmaker, store, name):
    async with _hub(backend_sessionmaker, store, _service(name)) as hub:
        view = await hub.views.resolve(
            name, code={"columns": [{"field": "standing"}, {"field": "profile.gone", "total": "sum"}]}
        )
        assert view.sources["columns"] == "code"
        assert [column.field for column in view.config.columns or ()] == ["standing"]
        assert ViewWarning("columns", "field_missing", "profile.gone") in view.warnings
        with pytest.raises(ValidationFailed):
            await hub.views.resolve(name, code={"columns": "standing"})
        with pytest.raises(ValidationFailed):
            await hub.views.resolve(name, owner="")
