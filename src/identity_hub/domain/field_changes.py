"""Изменение скалярного поля для журнала."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from uuid import UUID

type ChangeKind = Literal["initial", "change", "correction", "removed"]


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
