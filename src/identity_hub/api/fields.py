"""Чтение каталога и итогов по полям сервиса."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID

from identity_hub.api._base import Namespace
from identity_hub.api.identities import Page
from identity_hub.domain.field_aggregate import SYSTEM_GROUP_COLUMNS, AggregateSpec, FieldAggregate, Measure
from identity_hub.domain.field_changes import FieldHistoryEntry
from identity_hub.domain.field_series import FieldSeriesPoint, SeriesBucket, SeriesMode
from identity_hub.domain.fields import FieldCatalog
from identity_hub.domain.profile_query import NUMERIC_KINDS
from identity_hub.domain.query import SearchQuery, parse_query
from identity_hub.errors import ValidationFailed
from identity_hub.field_history import init_history, read_history
from identity_hub.field_totals import read_series, rebuild_hours
from identity_hub.read.search import AccountSearchOptions
from identity_hub.service import Service

__all__ = ["Fields"]


class Fields(Namespace):
    """Каталог полей: `space.fields`."""

    __slots__ = ()

    async def catalog(self, service: str) -> FieldCatalog:
        """Вернуть каталог текущего объявления сервиса."""
        return (await self._space.hub.resolve_service(service)).fields

    async def history(
        self,
        identity_id: UUID,
        field: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> Page[FieldHistoryEntry]:
        """История поля аккаунта от новых записей к старым: `start <= changed_at < end`.

        `field` — ключ каталога с `history=True`, иначе `ValidationFailed`. `limit` — от 1 до 500;
        `next_cursor` передаётся в `after` следующего вызова, строки с одинаковым временем не
        теряются. Аккаунт другого пространства — `NotFound`.
        """
        items, cursor = await read_history(
            self._space, identity_id, field, start=start, end=end, limit=limit, after=after
        )
        return Page(items, cursor)

    async def init_history(
        self, service: str | Service[Any, Any], *, batch_size: int = 500, actor: str = "init-history"
    ) -> int:
        """Записать текущие значения полей с историей как `initial` и вернуть число строк.

        Для полей, у которых строк ещё нет; значение `None` и умолчание модели пропускаются.
        Повтор не создаёт дублей, прерванный запуск продолжается. CLI: `identity-hub fields init-history`.
        """
        return await init_history(self._space, service, batch_size=batch_size, actor=actor)

    async def series(
        self,
        service: str,
        field: str,
        *,
        mode: SeriesMode = "increase",
        start: datetime,
        end: datetime,
        bucket: SeriesBucket = "hour",
    ) -> list[FieldSeriesPoint]:
        """Ряд числового поля с историей по часам или суткам пространства, от старых точек к новым.

        `mode="increase"`: прирост минус убыль за интервал, сумма пересчитанных часов
        (`ih_field_hours`); `initial` и `correction` в прирост не входят. `mode="balance"`:
        остаток всех аккаунтов сервиса по срезам на начало часа (`ih_field_samples`); у часа это
        срез в его начале, у суток последний срез суток, то есть значение на их конец.
        Интервал без пересчитанного часа или среза даёт `value=None`, а не ноль. Сутки
        считаются в часовом поясе пространства. Не больше 1000 точек.
        """
        return await read_series(self._space, service, field, mode=mode, start=start, end=end, bucket=bucket)

    async def rebuild_hours(self, *, start: datetime, end: datetime, force: bool = False) -> int:
        """Пересчитать приросты полей пространства за `[start, end)` из журнала и вернуть число строк.

        Границы расширяются до целых часов, будущие часы не трогаются, повтор даёт тот же
        результат. Обычно пересчёт идёт сам в фоне диспетчера; ручной нужен после сбоя или
        правки журнала. Период старше `Retention.field_changes` требует `force=True`.
        """
        return await rebuild_hours(self._space, start=start, end=end, force=force)

    async def aggregate(
        self,
        service: str,
        *,
        measures: Sequence[Measure],
        group_by: str | None = None,
        query: str | SearchQuery = "",
        options: AccountSearchOptions | None = None,
    ) -> FieldAggregate:
        """Подсчитать меры по всем аккаунтам сервиса, подходящим под условия поиска."""
        scope = await self._space.hub.resolve_service(service)
        catalog = scope.fields
        resolved = []
        for measure in measures:
            field = catalog.get(measure.field)
            if field is None or field.source == "system":
                raise ValidationFailed(f"неизвестное поле меры: {measure.field}")
            action = measure.action
            if action != "count" and (
                action not in field.aggregate
                or not (
                    (action in ("sum", "avg", "min", "max") and field.kind in NUMERIC_KINDS)
                    or (action in ("min", "max") and field.kind in ("date", "datetime"))
                )
            ):
                raise ValidationFailed(f"{field.key}: недопустимый агрегат {action}")
            resolved.append((field, action))

        group = catalog.get(group_by) if group_by is not None else None
        if group_by is None or group_by in SYSTEM_GROUP_COLUMNS:
            spec = AggregateSpec(tuple(resolved), group_by)
        elif (
            group is None
            or group.source == "system"
            or group.kind
            not in (
                "enum",
                "text",
                "bool",
                "integer",
                "date",
            )
        ):
            raise ValidationFailed(f"недопустимое поле группировки: {group_by}")
        else:
            spec = AggregateSpec(tuple(resolved), group)
        if len(spec.namespaces) > 5:
            raise ValidationFailed("агрегаты: не больше пяти неймспейсов на запрос")

        q = parse_query(query) if isinstance(query, str) else query
        search_scope = None
        if not q.services or service in q.services:
            q = replace(q, services=frozenset({service}))
            search_scope = scope
        flt = await self._space._search_filter(q, options, scope=search_scope)
        async with self._space._tx(own=True) as tx:
            return await tx.aggregate_fields(service, flt, spec)
