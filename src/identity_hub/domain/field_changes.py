"""Изменение скалярного поля для журнала."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel
from pydantic.fields import FieldInfo as ModelFieldInfo
from pydantic_core import PydanticUndefined, to_jsonable_python

from identity_hub.domain.fields import FieldInfo, field_annotation
from identity_hub.errors import ValidationFailed

type ChangeKind = Literal["initial", "change", "correction", "removed"]
NUMERIC_KINDS = frozenset({"integer", "number", "decimal"})


@dataclass(frozen=True, slots=True, kw_only=True)
class FieldChange:
    """Значения одного поля до и после команды."""

    field: str
    kind: ChangeKind
    actor: str
    old_num: Decimal | None = None
    new_num: Decimal | None = None
    delta: Decimal | None = None
    old_text: str | None = None
    new_text: str | None = None
    lease_id: UUID | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("initial", "change", "correction", "removed"):
            raise ValidationFailed("неизвестный вид изменения поля")
        if (self.old_num is not None or self.new_num is not None or self.delta is not None) and (
            self.old_text is not None or self.new_text is not None
        ):
            raise ValidationFailed("числовые и текстовые значения изменения несовместимы")


@dataclass(frozen=True, slots=True, kw_only=True)
class FieldHistoryEntry:
    """Строка истории поля для `space.fields.history`.

    `old` и `new` — `Decimal` у числовых полей и строка у остальных; `delta` есть только у
    числовых `change` и `correction`.
    """

    changed_at: datetime
    kind: ChangeKind
    old: Decimal | str | None
    new: Decimal | str | None
    delta: Decimal | None
    actor: str
    lease_id: UUID | None
    reason: str | None

    @classmethod
    def from_change(cls, change: FieldChange, changed_at: datetime) -> FieldHistoryEntry:
        numeric = change.old_num is not None or change.new_num is not None
        return cls(
            changed_at=changed_at,
            kind=change.kind,
            old=change.old_num if numeric else change.old_text,
            new=change.new_num if numeric else change.new_text,
            delta=change.delta,
            actor=change.actor,
            lease_id=change.lease_id,
            reason=change.reason,
        )


def choose_kind(
    old: Any,
    new: Any,
    *,
    explicit: bool,
    has_history: bool,
    default: Any = None,
    correction: bool = False,
) -> ChangeKind | None:
    """Выбрать вид строки по правилам первого значения и последующих изменений."""
    if old == new:
        return None
    if old is None:
        return "initial" if explicit else None
    if new is None:
        return "removed"
    if not has_history and old == default:
        return "initial"
    return "correction" if correction else "change"


def numeric_value(value: Any) -> Decimal | None:
    """Привести JSON-число или строку Decimal к точному представлению."""
    if value is None:
        return None
    try:
        if isinstance(value, bool):
            raise InvalidOperation
        number = Decimal(str(value))
        if not number.is_finite():
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        raise ValidationFailed("значение числового поля должно быть конечным числом") from None
    return number


def decimal_add(left: Decimal, right: Decimal) -> Decimal:
    """Сложить числа без округления текущим контекстом Decimal."""
    precision = (
        max(left.adjusted(), right.adjusted())
        - min(int(left.as_tuple().exponent), int(right.as_tuple().exponent))
        + 2
    )
    with localcontext() as context:
        context.prec = max(context.prec, precision)
        return left + right


def field_change(
    field: FieldInfo,
    old: Any,
    new: Any,
    *,
    explicit: bool,
    has_history: bool,
    default: Any = None,
    correction: bool = False,
    actor: str,
    lease_id: UUID | None = None,
    reason: str | None = None,
) -> FieldChange | None:
    """Сравнить значения поля и подготовить строку журнала."""
    numeric = field.kind in NUMERIC_KINDS
    if numeric:
        old, new, default = numeric_value(old), numeric_value(new), numeric_value(default)
    kind = choose_kind(
        old, new, explicit=explicit, has_history=has_history, default=default, correction=correction
    )
    if kind is None:
        return None
    if numeric:
        # У первого известного значения нет движения; коррекция хранит разницу для сверки остатка.
        delta = (
            decimal_add(new, old.copy_negate())
            if kind in ("change", "correction") and old is not None and new is not None
            else None
        )
        return FieldChange(
            field=field.key,
            kind=kind,
            actor=actor,
            lease_id=lease_id,
            reason=reason,
            old_num=old,
            new_num=new,
            delta=delta,
        )
    return FieldChange(
        field=field.key,
        kind=kind,
        actor=actor,
        lease_id=lease_id,
        reason=reason,
        old_text=_text_value(old),
        new_text=_text_value(new),
    )


def _text_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def value_at(value: Any, path: tuple[str, ...]) -> Any:
    """Значение по пути внутри модели или JSON-документа; отсутствующий путь — `None`."""
    for name in path:
        if isinstance(value, BaseModel):
            value = getattr(value, name, None)
        elif isinstance(value, Mapping):
            value = value.get(name)
        else:
            return None
    return value


def is_explicit(value: Any, path: tuple[str, ...]) -> bool:
    """Передал ли вызывающий значение по пути сам, а не получил его умолчанием модели."""
    for name in path:
        if isinstance(value, BaseModel) and name in value.model_fields_set:
            value = getattr(value, name)
        elif isinstance(value, Mapping) and name in value:
            value = value[name]
        else:
            return False
    return True


def model_default(field: ModelFieldInfo, previous: Mapping[str, Any]) -> Any:
    """Умолчание поля модели, в том числе из `default_factory`."""
    if field.default_factory is None:
        return field.default
    if getattr(field, "default_factory_takes_validated_data", False):
        return field.get_default(call_default_factory=True, validated_data=dict(previous))
    return field.get_default(call_default_factory=True)


def default_value(model: type[BaseModel], path: tuple[str, ...], previous: Mapping[str, Any]) -> Any:
    """JSON-значение умолчания модели по пути; нет умолчания — `None`."""
    for index, name in enumerate(path):
        field = model.model_fields[name]
        default = model_default(field, previous)
        if default is not PydanticUndefined and default is not None:
            return to_jsonable_python(value_at(default, path[index + 1 :]))
        annotation, _ = field_annotation(field.annotation)
        if not isinstance(annotation, type) or not issubclass(annotation, BaseModel):
            return None
        model = annotation
        nested = previous.get(name)
        previous = nested if isinstance(nested, Mapping) else {}
    return None


def document_changes(
    model: type[BaseModel],
    fields: Iterable[FieldInfo],
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    explicit: Any,
    *,
    existing: Collection[str],
    actor: str,
    correction: bool = False,
    reason: str | None = None,
    baselines: Mapping[str, Decimal] | None = None,
    lease_id: UUID | None = None,
) -> list[FieldChange]:
    """Строки журнала для полей документа с историей.

    `existing` — ключи полей, у которых уже есть строки; `explicit` — то, что передал вызывающий;
    `baselines` — остатки до прибавки `increment` (у поля без истории сначала пишется `initial`).
    """
    changes: list[FieldChange] = []
    for field in fields:
        before, after = value_at(old, field.path), value_at(new, field.path)
        has_history = field.key in existing
        if baselines is not None and field.key in baselines:
            baseline = baselines[field.key]
            if not has_history or before is None:
                changes.append(
                    FieldChange(
                        field=field.key,
                        kind="initial",
                        new_num=baseline,
                        actor=actor,
                        lease_id=lease_id,
                    )
                )
            before = baseline
            has_history = True
        change = field_change(
            field,
            before,
            after,
            explicit=is_explicit(explicit, field.path),
            has_history=has_history,
            default=(
                default_value(model, field.path, old)
                if before is not None and after is not None and before != after and not has_history
                else None
            ),
            actor=actor,
            correction=correction,
            reason=reason,
            lease_id=lease_id,
        )
        if change is not None:
            changes.append(change)
    return changes


def initial_change(
    model: type[BaseModel], field: FieldInfo, document: Mapping[str, Any], *, actor: str
) -> FieldChange | None:
    """Текущее значение поля как `initial` для `init-history`; `None` и умолчание модели пропускаются.

    Умолчание не считается известным значением, как и при обычной записи: первое отличное от
    него значение станет `initial`.
    """
    value = value_at(document, field.path)
    if value is None:
        return None
    default = default_value(model, field.path, document)
    if field.kind in NUMERIC_KINDS:
        if numeric_value(value) == numeric_value(default):
            return None
    elif value == default:
        return None
    return field_change(field, None, value, explicit=True, has_history=False, actor=actor)
