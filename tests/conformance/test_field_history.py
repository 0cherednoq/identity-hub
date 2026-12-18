"""BN5.2 (CF2.6–CF2.8): история профиля и атрибутов, чтение, срок хранения и init-history."""

from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import delete
from tests.fixtures.field_history import (
    COINS,
    LEDGER,
    LEVEL,
    NICKNAME,
    RATING,
    LedgerProfile,
    register_ledger,
)

from identity_hub import (
    IdentityCreate,
    IdentityHub,
    ImportRecord,
    NotFound,
    Retention,
    SpaceHandle,
    ValidationFailed,
)
from identity_hub.domain.field_changes import FieldChange
from identity_hub.postgres.models import FieldChangeRecord

pytestmark = pytest.mark.conformance

KEEP = timedelta(days=3650)


@pytest.fixture
async def ledger(space: SpaceHandle) -> SpaceHandle:
    await register_ledger(space.hub)
    return space


async def _rows(space: SpaceHandle, identity_id: UUID, field: str) -> list[tuple[str, Any, Any, Any]]:
    """(kind, old, new, delta) от старых к новым."""
    async with space._tx(own=True) as tx:
        rows = await tx.list_field_changes(identity_id, field)
    return [
        (
            row.kind,
            row.old_num if row.old_text is None else row.old_text,
            row.new_num if row.new_text is None else row.new_text,
            row.delta,
        )
        for row in reversed(rows)
    ]


async def _create(space: SpaceHandle, ref: str, **values: Any) -> UUID:
    identity = await space.identities.create(
        IdentityCreate(service=LEDGER, external_ref=ref, **values), actor="creator"
    )
    return identity.id


async def test_create_writes_initial_for_explicit_values(ledger: SpaceHandle) -> None:
    identity_id = await _create(
        ledger,
        "explicit",
        profile={"nickname": "neo", "token": "секрет"},
        attributes={"rating": "4.50"},
    )

    assert await _rows(ledger, identity_id, NICKNAME) == [("initial", None, "neo", None)]
    assert await _rows(ledger, identity_id, RATING) == [("initial", None, Decimal("4.50"), None)]
    # умолчание модели не передавалось: это не известное значение
    assert await _rows(ledger, identity_id, LEVEL) == []
    # секретное поле не попадает ни в каталог, ни в журнал
    assert "profile.token" not in LEDGER.fields
    async with ledger._tx(own=True) as tx:
        assert await tx.list_field_changes(identity_id, "profile.token") == []
        rows = await tx.list_field_changes(identity_id, NICKNAME)
    assert rows[0].actor == "creator" and rows[0].service == "ledger"

    other = await ledger.identities.create(
        IdentityCreate(service=LEDGER, external_ref="model", profile=LedgerProfile(level=3)), actor="creator"
    )
    assert await _rows(ledger, other.id, LEVEL) == [("initial", None, Decimal("3"), None)]
    assert await _rows(ledger, other.id, NICKNAME) == []


async def test_update_paths_follow_the_journal_rules(ledger: SpaceHandle) -> None:
    identity_id = await _create(ledger, "updates", profile={"nickname": "neo"})

    await ledger.identities.update(identity_id, profile={"level": 5}, actor="sync")
    await ledger.identities.update(identity_id, profile={"level": 7, "city": "Рига"}, actor="worker")
    await ledger.identities.update(identity_id, profile={"nickname": "trinity"}, actor="operator")
    await ledger.identities.update(identity_id, profile={"nickname": None}, actor="operator")
    await ledger.identities.update(identity_id, profile={"city": "Осло"}, actor="worker")  # без истории
    await ledger.identities.replace_profile(identity_id, LedgerProfile(level=9), actor="admin")
    await ledger.identities.replace_attributes(identity_id, {"rating": 3}, actor="admin")
    await ledger.identities.replace_attributes(identity_id, {"rating": "3.0", "region": "us"}, actor="admin")

    # прежнее значение — умолчание модели, строк ещё нет: первое известное значение, умолчание в old
    assert await _rows(ledger, identity_id, LEVEL) == [
        ("initial", Decimal("0"), Decimal("5"), None),
        ("change", Decimal("5"), Decimal("7"), Decimal("2")),
        ("change", Decimal("7"), Decimal("9"), Decimal("2")),
    ]
    assert await _rows(ledger, identity_id, NICKNAME) == [
        ("initial", None, "neo", None),
        ("change", "neo", "trinity", None),
        ("removed", "trinity", None, None),
    ]
    # 3 и 3.0 равны как Decimal: второй вызов строки не добавляет
    assert await _rows(ledger, identity_id, RATING) == [("initial", None, Decimal("3"), None)]
    async with ledger._tx(own=True) as tx:
        actors = [row.actor for row in reversed(await tx.list_field_changes(identity_id, LEVEL))]
    assert actors == ["sync", "worker", "admin"]


async def test_create_many_and_import_write_initial_rows(ledger: SpaceHandle) -> None:
    result = await ledger.identities.create_many(
        [
            IdentityCreate(service=LEDGER, external_ref=f"many-{index}", profile={"level": index + 1})
            for index in range(3)
        ],
        actor="batch",
    )
    for index, identity in enumerate(result.created):
        assert await _rows(ledger, identity.id, LEVEL) == [("initial", None, Decimal(index + 1), None)]

    report = await ledger.imports.run(
        service="ledger",
        records=[
            ImportRecord("imp-1", profile={"nickname": "a", "level": 2}, attributes={"rating": "1.5"}),
            ImportRecord("imp-2"),
        ],
        actor="importer",
    )
    first, second = report.created
    assert await _rows(ledger, first, NICKNAME) == [("initial", None, "a", None)]
    assert await _rows(ledger, first, LEVEL) == [("initial", None, Decimal("2"), None)]
    assert await _rows(ledger, first, RATING) == [("initial", None, Decimal("1.5"), None)]
    assert await _rows(ledger, second, LEVEL) == []

    updated = await ledger.imports.run(
        service="ledger",
        records=[
            ImportRecord("imp-1", profile={"level": 4}),
            ImportRecord("imp-2", profile={"nickname": "b"}),
        ],
        on_existing="update",
        actor="importer",
    )
    assert set(updated.updated) == {first, second}
    assert await _rows(ledger, first, LEVEL) == [
        ("initial", None, Decimal("2"), None),
        ("change", Decimal("2"), Decimal("4"), Decimal("2")),
    ]
    assert await _rows(ledger, first, NICKNAME) == [("initial", None, "a", None)]
    assert await _rows(ledger, second, NICKNAME) == [("initial", None, "b", None)]


async def test_delete_keeps_numeric_and_drops_text_history(ledger: SpaceHandle) -> None:
    identity_id = await _create(ledger, "gone", profile={"nickname": "neo", "level": 2})

    await ledger.identities.delete(identity_id, actor="admin")

    assert await _rows(ledger, identity_id, NICKNAME) == []
    assert await _rows(ledger, identity_id, LEVEL) == [("initial", None, Decimal("2"), None)]


async def test_history_pages_without_gaps_on_equal_time(ledger: SpaceHandle) -> None:
    identity_id = await _create(ledger, "pages")
    changes = [
        FieldChange(
            field=LEVEL,
            kind="change",
            old_num=Decimal(step),
            new_num=Decimal(step + 1),
            delta=Decimal(1),
            actor="test",
        )
        for step in range(5)
    ]
    async with ledger._tx(own=True) as tx:
        await tx.insert_field_changes(identity_id, "ledger", changes)  # один запрос: одно время

    seen: list[Decimal | str | None] = []
    after = None
    while True:
        page = await ledger.fields.history(identity_id, LEVEL, limit=2, after=after)
        seen.extend(entry.new for entry in page.items)
        after = page.next_cursor
        if after is None:
            break
    assert seen == [Decimal(5), Decimal(4), Decimal(3), Decimal(2), Decimal(1)]

    entry = (await ledger.fields.history(identity_id, LEVEL, limit=1)).items[0]
    assert entry.kind == "change" and entry.old == Decimal(4) and entry.delta == Decimal(1)
    assert entry.actor == "test" and entry.lease_id is None
    moment = entry.changed_at
    assert len((await ledger.fields.history(identity_id, LEVEL, start=moment)).items) == 5
    assert (await ledger.fields.history(identity_id, LEVEL, end=moment)).items == []
    assert (await ledger.fields.history(identity_id, LEVEL, start=moment + timedelta(seconds=1))).items == []


async def test_history_text_values_and_errors(ledger: SpaceHandle) -> None:
    identity_id = await _create(ledger, "errors", profile={"nickname": "neo"})

    page = await ledger.fields.history(identity_id, NICKNAME)
    assert [(entry.kind, entry.old, entry.new, entry.delta) for entry in page.items] == [
        ("initial", None, "neo", None)
    ]
    assert page.next_cursor is None

    with pytest.raises(ValidationFailed, match="история поля не ведётся"):
        await ledger.fields.history(identity_id, "profile.city")
    with pytest.raises(ValidationFailed, match="нет в каталоге"):
        await ledger.fields.history(identity_id, "profile.absent")
    with pytest.raises(ValidationFailed, match="курсор"):
        await ledger.fields.history(identity_id, NICKNAME, after="не-курсор")
    with pytest.raises(ValidationFailed, match="limit"):
        await ledger.fields.history(identity_id, NICKNAME, limit=0)

    other = await ledger.hub.spaces.ensure("other-history")
    with pytest.raises(NotFound):
        await other.fields.history(identity_id, NICKNAME)


async def test_retention_keeps_last_row_of_each_field(
    ledger: SpaceHandle, hub_under_test: IdentityHub
) -> None:
    identity_id = await _create(ledger, "retention", profile={"nickname": "neo", "level": 1})
    await ledger.identities.update(identity_id, profile={"level": 2, "nickname": "trinity"}, actor="t")
    await ledger.identities.update(identity_id, profile={"level": 3}, actor="t")
    store = hub_under_test._store

    kept = await store.cleanup_maintenance({"field_changes": KEEP}, frozenset({"field_changes"}))
    assert kept == {"field_changes": 0}

    counts = await store.cleanup_maintenance(
        {"field_changes": timedelta(hours=-1)}, frozenset({"field_changes"}), batch_size=1
    )
    assert counts == {"field_changes": 3}
    assert await _rows(ledger, identity_id, LEVEL) == [("change", Decimal("2"), Decimal("3"), Decimal("1"))]
    assert await _rows(ledger, identity_id, NICKNAME) == [("change", "neo", "trinity", None)]

    again = await store.cleanup_maintenance(
        {"field_changes": timedelta(hours=-1)}, frozenset({"field_changes"})
    )
    assert again == {"field_changes": 0}


def test_retention_term_for_field_changes() -> None:
    assert Retention().field_changes == timedelta(days=365)


async def test_daily_maintenance_cleans_field_changes(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    await space.ref()
    report = await hub_under_test.maintenance.run_all()

    assert "field_changes" in report.counts


async def _forget_history(hub: IdentityHub, backend_sessionmaker: Any) -> None:
    """Журнал до включения истории: строк ещё нет, а значения уже есть."""
    if backend_sessionmaker is None:
        hub._store._state.field_changes.clear()  # type: ignore[attr-defined]
        return
    async with backend_sessionmaker.begin() as session:
        await session.execute(delete(FieldChangeRecord))


async def test_init_history_writes_current_values_once(
    ledger: SpaceHandle, hub_under_test: IdentityHub, backend_sessionmaker: Any
) -> None:
    rich = await _create(ledger, "rich", profile={"nickname": "neo", "level": 4}, attributes={"rating": 2})
    plain = await _create(ledger, "plain")
    await ledger.data.patch(rich, "ledger.wallet", {"coins": 150}, actor="sync")
    await ledger.data.patch(plain, "ledger.wallet", {"coins": 0}, actor="sync")
    await _forget_history(hub_under_test, backend_sessionmaker)

    assert await ledger.fields.init_history("ledger", batch_size=1) == 4

    assert await _rows(ledger, rich, NICKNAME) == [("initial", None, "neo", None)]
    assert await _rows(ledger, rich, LEVEL) == [("initial", None, Decimal("4"), None)]
    assert await _rows(ledger, rich, RATING) == [("initial", None, Decimal("2"), None)]
    assert await _rows(ledger, rich, COINS) == [("initial", None, Decimal("150"), None)]
    # пусто и умолчание модели — не известные значения
    for field in (NICKNAME, LEVEL, RATING, COINS):
        assert await _rows(ledger, plain, field) == []
    async with ledger._tx(own=True) as tx:
        assert {row.actor for row in await tx.list_field_changes(rich, LEVEL)} == {"init-history"}

    assert await ledger.fields.init_history(LEDGER) == 0  # повтор без дублей
    await ledger.data.increment(rich, "ledger.wallet", {"coins": 5}, actor="worker")
    assert await _rows(ledger, rich, COINS) == [
        ("initial", None, Decimal("150"), None),
        ("change", Decimal("150"), Decimal("155"), Decimal("5")),
    ]
    assert await ledger.fields.init_history("fake_tg") == 0  # у сервиса нет полей с историей


async def test_init_history_resumes_after_failure(
    ledger: SpaceHandle,
    hub_under_test: IdentityHub,
    backend_sessionmaker: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = [await _create(ledger, f"resume-{index}", profile={"level": index + 1}) for index in range(3)]
    await _forget_history(hub_under_test, backend_sessionmaker)
    async with ledger._tx(own=True) as tx:
        tx_type = type(tx)
    original = tx_type.insert_field_changes_many
    calls = 0

    async def fail_second(self: Any, changes: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("обрыв")
        await original(self, changes)

    monkeypatch.setattr(tx_type, "insert_field_changes_many", fail_second)
    with pytest.raises(RuntimeError, match="обрыв"):
        await ledger.fields.init_history("ledger", batch_size=1)
    monkeypatch.setattr(tx_type, "insert_field_changes_many", original)

    assert sum([len(await _rows(ledger, identity_id, LEVEL)) for identity_id in ids]) == 1
    assert await ledger.fields.init_history("ledger", batch_size=1) == 2
    for index, identity_id in enumerate(ids):
        assert await _rows(ledger, identity_id, LEVEL) == [("initial", None, Decimal(index + 1), None)]


async def test_init_history_validates_arguments(ledger: SpaceHandle) -> None:
    with pytest.raises(ValidationFailed, match="batch_size"):
        await ledger.fields.init_history("ledger", batch_size=0)
    with pytest.raises(ValidationFailed, match="actor"):
        await ledger.fields.init_history("ledger", actor=" ")
