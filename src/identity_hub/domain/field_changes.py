"""Изменение скалярного поля для журнала."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Literal
from uuid import UUID

from identity_hub.domain.fields import FieldInfo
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
