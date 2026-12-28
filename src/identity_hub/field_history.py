"""Чтение журнала полей и запись текущих значений как `initial` (`init-history`)."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import BaseModel

from identity_hub.domain.field_changes import FieldHistoryEntry, initial_change
from identity_hub.domain.fields import DataNamespace, FieldInfo
from identity_hub.errors import ValidationFailed
from identity_hub.service import Service
from identity_hub.store.base import IdentityFieldChange, IdentityRow

if TYPE_CHECKING:
    from identity_hub._space import SpaceBase

__all__ = ["MAX_HISTORY_PAGE", "init_history", "read_history"]

MAX_HISTORY_PAGE = 500


def _encode_cursor(changed_at: datetime, change_id: int) -> str:
    raw = f"{changed_at.isoformat()}|{change_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        stamp, _, change_id = base64.urlsafe_b64decode(padded).decode().partition("|")
        changed_at = datetime.fromisoformat(stamp)
        if changed_at.tzinfo is None:
            raise ValueError
        return changed_at, int(change_id)
    except (ValueError, UnicodeDecodeError):
        raise ValidationFailed("некорректный курсор пагинации") from None


async def read_history(
    space: SpaceBase,
    identity_id: UUID,
    field: str,
    *,
    start: datetime | None,
    end: datetime | None,
    limit: int,
    after: str | None,
) -> tuple[list[FieldHistoryEntry], str | None]:
    """Страница истории поля аккаунта от новых записей к старым и курсор следующей страницы."""
    if not 1 <= limit <= MAX_HISTORY_PAGE:
        raise ValidationFailed(f"limit: от 1 до {MAX_HISTORY_PAGE}")
    for name, moment in (("start", start), ("end", end)):
        if moment is not None and moment.tzinfo is None:
            raise ValidationFailed(f"{name}: время должно содержать часовой пояс")
    before = _decode_cursor(after) if after is not None else None
    async with space._tx(own=True) as tx:
        identity = await space._identity(tx, identity_id)
        service = await space.hub._resolve_service(identity.service, include_disabled=True)
        info = service.fields.get(field)
        if info is None:
            raise ValidationFailed(f"{field}: поля нет в каталоге сервиса {service.name}")
        if not info.history:
            raise ValidationFailed(f"{field}: история поля не ведётся; включите DataField(history=True)")
        rows = await tx.read_field_changes(
            identity_id, field, start=start, end=end, before=before, limit=limit + 1
        )
    page = rows[:limit]
    cursor = _encode_cursor(page[-1].changed_at, page[-1].id) if len(rows) > limit else None
    return [FieldHistoryEntry.from_change(row, row.changed_at) for row in page], cursor


async def init_history(
    space: SpaceBase, service: str | Service[Any, Any], *, batch_size: int, actor: str
) -> int:
    """Записать текущие значения полей с историей как `initial`; вернуть число строк.

    Аккаунты идут пачками по id, каждая пачка — своя транзакция под блокировкой аккаунтов, как у
    обычной записи. Поле, у которого уже есть строки, пропускается: повтор не создаёт дублей, а
    прерванный запуск продолжается с того места, где остановился.
    """
    if batch_size < 1:
        raise ValidationFailed("batch_size должен быть положительным")
    if not actor.strip():
        raise ValidationFailed("actor: требуется имя автора")
    svc = await space.hub.resolve_service(service)
    fields = [field for field in svc.fields.values() if field.history]
    if not fields:
        return 0
    namespaces: dict[str, DataNamespace] = {}
    for field in fields:
        if field.source == "data" and field.namespace is not None:
            declaration = svc.data[field.namespace]
            namespaces[field.namespace] = (
                declaration if isinstance(declaration, DataNamespace) else DataNamespace(declaration)
            )
    keys = [field.key for field in fields]
    written = 0
    after: UUID | None = None
    while True:
        async with space._tx(own=True) as tx:
            page = await tx.identities_page(svc.name, after, batch_size)
            if not page:
                return written
            ids = [row.id for row in page]
            await tx.lock_identities(ids)
            rows = await tx.get_identities(ids)  # значения после блокировки; удалённые выпадают
            documents = {name: await tx.load_data_many(ids, name) for name in namespaces}
            existing = await tx.field_history_keys(ids, keys)
            changes: list[IdentityFieldChange] = []
            for row in rows:
                for field in fields:
                    if (row.id, field.key) in existing:
                        continue
                    source = _source(svc, namespaces, documents, row, field)
                    if source is None:
                        continue
                    change = initial_change(source[0], field, source[1], actor=actor)
                    if change is not None:
                        changes.append(IdentityFieldChange(row.id, row.service, change))
            await tx.insert_field_changes_many(changes)
        written += len(changes)
        if len(page) < batch_size:
            return written
        after = page[-1].id


def _source(
    service: Service[Any, Any],
    namespaces: Mapping[str, DataNamespace],
    documents: Mapping[str, Mapping[UUID, Any]],
    row: IdentityRow,
    field: FieldInfo,
) -> tuple[type[BaseModel], Mapping[str, Any]] | None:
    """Модель и документ, в котором лежит значение поля; документа нужной версии нет — `None`."""
    if field.source == "profile":
        return service.profile, row.profile
    if field.source == "attributes":
        return service.attributes, row.attributes
    if field.source != "data" or field.namespace is None:
        return None
    declaration = namespaces[field.namespace]
    document = documents[field.namespace].get(row.id)
    if document is None or document.schema_version != declaration.version:
        return None
    return declaration.model, document.data
