"""Меры и результаты итогов по полям аккаунтов."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Context, Decimal
from typing import Literal, cast

from identity_hub.domain.fields import FieldInfo

__all__ = ["AggregateGroup", "FieldAggregate", "Measure", "MeasureResult"]

GROUP_LIMIT = 50
SYSTEM_GROUP_COLUMNS = {
    "lifecycle": "lifecycle",
    "standing": "standing",
    "auth": "auth_state",
    "availability": "availability",
    "service": "service",
}

type MeasureAction = Literal["sum", "avg", "min", "max", "count"]
type MeasureValue = Decimal | int | date | datetime
type GroupKey = str | bool | int | float | date | None


@dataclass(frozen=True, slots=True)
class Measure:
    """Поле каталога и действие над его значениями."""

    field: str
    action: MeasureAction


@dataclass(frozen=True, slots=True)
class MeasureResult:
    """Значение меры и число прочитанных и битых значений."""

    value: MeasureValue | None
    with_value: int
    invalid: int


@dataclass(frozen=True, slots=True)
class AggregateGroup:
    """Итоги группы или всей выборки в порядке запрошенных мер."""

    key: GroupKey
    accounts: int
    measures: tuple[MeasureResult, ...]
    other: bool = False


@dataclass(frozen=True, slots=True)
class FieldAggregate:
    """Общий итог и группы отобранных аккаунтов."""

    total: AggregateGroup
    groups: tuple[AggregateGroup, ...]


@dataclass(frozen=True, slots=True)
class AggregateSpec:
    """Меры с разрешёнными путями и поле группировки."""

    measures: tuple[tuple[FieldInfo, MeasureAction], ...]
    group_by: FieldInfo | str | None

    @property
    def namespaces(self) -> tuple[str, ...]:
        fields = [field for field, _ in self.measures]
        if isinstance(self.group_by, FieldInfo):
            fields.append(self.group_by)
        return tuple(dict.fromkeys(field.namespace for field in fields if field.namespace is not None))

    def group_key(self, value: GroupKey | Decimal) -> GroupKey:
        if value is None:
            return None
        if isinstance(self.group_by, FieldInfo) and self.group_by.kind == "enum":
            return cast(GroupKey, self.group_by.choices[cast(int, value)])
        return int(value) if isinstance(value, Decimal) else value


def measure_result(
    action: MeasureAction, value: MeasureValue | None, with_value: int, invalid: int
) -> MeasureResult:
    if action == "avg" and isinstance(value, Decimal):
        value = Context(prec=34, rounding=ROUND_HALF_EVEN).divide(value, Decimal(with_value))
    return MeasureResult(value, with_value, invalid)


def enum_group_choices(field: FieldInfo) -> Iterator[tuple[int, str | int | float | bool]]:
    """Допустимые скалярные ключи перечисления в порядке объявления."""
    for index, choice in enumerate(field.choices):
        if isinstance(choice, (str, int, float, bool)):
            yield index, choice
