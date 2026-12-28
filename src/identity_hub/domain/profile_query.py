"""Вложенные условия и значения сортировки профиля."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError

from identity_hub.domain.fields import FieldInfo, FieldKind, field_annotation
from identity_hub.errors import ValidationFailed

NUMERIC_KINDS = frozenset({"integer", "number", "decimal"})
TYPED_EQUALITY_KINDS = frozenset({"decimal", "datetime"})
# Группы: целая часть, дробная часть и порядок. Ограничения отражают диапазон numeric PostgreSQL.
DECIMAL_PATTERN = r"^[+-]?([0-9]*)(?:\.([0-9]*))?(?:[eE]([+-]?[0-9]{1,6}))?$"
NUMERIC_INTEGER_DIGITS = 131072
NUMERIC_FRACTION_DIGITS = 16383

# Календарная дата, включая високосные годы, и время в формате JSON Pydantic.
_YEAR = r"(?!0000)[0-9]{4}"
_LEAP = r"(?:[0-9]{2}(?:0[48]|[2468][048]|[13579][26])|(?:0[48]|[2468][048]|[13579][26])00)"
_DAY = r"(?:0[1-9]|[12][0-9]|30)"
_DATE = (
    rf"(?:{_YEAR}-(?:(?:0[13578]|1[02])-(?:{_DAY}|31)|(?:0[469]|11)-{_DAY}"
    rf"|02-(?:0[1-9]|1[0-9]|2[0-8]))|{_LEAP}-02-29)"
)
DATE_PATTERN = rf"^{_DATE}$"
_OFFSET = r"[+-](?:[01][0-9]|2[0-3]):[0-5][0-9]"
OFFSET_PATTERN = rf"{_OFFSET}$"
DATETIME_PATTERN = (
    rf"^{_DATE}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]{{1,6}})?"
    rf"(?:Z|{_OFFSET})?$"
)


def expand_profile_filter(entries: Iterable[tuple[tuple[str, ...], Any]]) -> dict[str, Any]:
    """Развернуть пути полей в JSON-условие включения."""
    result: dict[str, Any] = {}
    for path, value in entries:
        target = result
        for part in path[:-1]:
            existing = target.get(part)
            if existing is None:
                nested: dict[str, Any] = {}
                target[part] = nested
                target = nested
            elif isinstance(existing, dict):
                target = existing
            else:
                raise ValidationFailed(f"фильтр профиля: конфликт пути {'.'.join(path)!r}")
        leaf = path[-1]
        existing = target.get(leaf)
        if isinstance(existing, dict) and not isinstance(value, Mapping):
            raise ValidationFailed(f"фильтр профиля: конфликт пути {'.'.join(path)!r}")
        target[leaf] = value
    return result


def profile_filter_value(model: type[BaseModel], field: FieldInfo, value: Any) -> Any:
    """Привести условие к JSON-представлению поля модели."""
    schema = model
    for part in field.path[:-1]:
        schema, _ = field_annotation(schema.model_fields[part].annotation)
    adapter: TypeAdapter[Any] = TypeAdapter(schema.model_fields[field.path[-1]].rebuild_annotation())
    try:
        if isinstance(value, bool) and field.kind in NUMERIC_KINDS:
            raise ValueError
        try:
            parsed = adapter.validate_python(value, strict=False)
        except ValidationError:
            if field.kind != "enum" or not isinstance(value, str):
                raise
            parsed = adapter.validate_python(json.loads(value), strict=False)
        result = adapter.dump_python(parsed, mode="json")
        if result is not None and field.kind in NUMERIC_KINDS and numeric_value(result, field.kind) is None:
            raise ValueError
        return result
    except (ValueError, OverflowError):
        raise ValidationFailed(f"{field.key}: значение не соответствует типу поля") from None


def document_value(document: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = document
    for part in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(part)
    return value


def _datetime_value(value: Any) -> datetime | None:
    if not isinstance(value, str) or not re.fullmatch(DATETIME_PATTERN, value):
        return None
    parsed = datetime.fromisoformat(value)
    try:
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except OverflowError:
        return None


@dataclass(frozen=True, slots=True)
class ProfileEquality:
    """Условие точного равенства типизированного значения профиля."""

    path: tuple[str, ...]
    expected: Decimal | datetime

    def matches(self, profile: Mapping[str, Any]) -> bool:
        value = document_value(profile, self.path)
        if isinstance(self.expected, Decimal):
            return numeric_value(value, "decimal") == self.expected
        return _datetime_value(value) == self.expected


def profile_equality(model: type[BaseModel], field: FieldInfo, value: Any) -> ProfileEquality:
    parsed = profile_filter_value(model, field, value)
    expected = numeric_value(parsed, "decimal") if field.kind == "decimal" else _datetime_value(parsed)
    if expected is None:
        raise ValidationFailed(f"{field.key}: значение не соответствует типу поля")
    return ProfileEquality(field.path, expected)


type ProfileCondition = dict[str, Any] | ProfileEquality


@dataclass(frozen=True, slots=True)
class ProfileSort:
    """Пути сортировки по сервисам и общий тип значения."""

    paths: Mapping[str, tuple[str, ...]]
    kind: FieldKind

    @property
    def cursor_kind(self) -> str:
        if self.kind in NUMERIC_KINDS:
            return "decimal"
        if self.kind in ("date", "datetime"):
            return self.kind
        return "string"

    def value(self, service: str, profile: Mapping[str, Any]) -> Any:
        path = self.paths.get(service)
        if path is None:
            return None
        value = document_value(profile, path)
        if self.kind in NUMERIC_KINDS or self.kind in ("date", "datetime"):
            return typed_scalar(value, self.kind)
        if value is None or isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False)


def typed_scalar(value: Any, kind: FieldKind) -> Decimal | date | None:
    """Прочитать числовое или календарное значение из хранимого JSON."""
    if kind == "date":
        return (
            date.fromisoformat(value)
            if isinstance(value, str) and re.fullmatch(DATE_PATTERN, value)
            else None
        )
    if kind == "datetime":
        return _datetime_value(value)
    return numeric_value(value, kind)


def numeric_value(value: Any, kind: FieldKind) -> Decimal | None:
    if kind == "decimal":
        if not isinstance(value, str) or (match := re.fullmatch(DECIMAL_PATTERN, value)) is None:
            return None
        whole, fraction, exponent = match.groups()
        shift = int(exponent or 0)
        if (
            not (whole or fraction)
            or len(whole) + shift > NUMERIC_INTEGER_DIGITS
            or len(fraction or "") - shift > NUMERIC_FRACTION_DIGITS
        ):
            return None
    elif type(value) not in (int, float):
        return None
    number = Decimal(str(value)) if not isinstance(value, int) else Decimal(value)
    if not number.is_finite() or (kind == "integer" and number != number.to_integral_value()):
        return None
    return number
