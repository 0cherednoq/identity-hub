"""Чтение каталога и итогов по полям сервиса."""

from collections.abc import Sequence
from dataclasses import replace

from identity_hub.api._base import Namespace
from identity_hub.domain.field_aggregate import SYSTEM_GROUP_COLUMNS, AggregateSpec, FieldAggregate, Measure
from identity_hub.domain.fields import FieldCatalog
from identity_hub.domain.profile_query import NUMERIC_KINDS
from identity_hub.domain.query import SearchQuery, parse_query
from identity_hub.errors import ValidationFailed
from identity_hub.read.search import AccountSearchOptions

__all__ = ["Fields"]


class Fields(Namespace):
    """Каталог полей: `space.fields`."""

    __slots__ = ()

    async def catalog(self, service: str) -> FieldCatalog:
        """Вернуть каталог текущего объявления сервиса."""
        return (await self._space.hub.resolve_service(service)).fields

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
