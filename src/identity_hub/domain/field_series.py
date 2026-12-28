"""Почасовые приросты, остатки на начало часа и точки ряда поля."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

__all__ = ["FieldBalance", "FieldHourTotals", "FieldSeriesPoint", "SeriesBucket", "SeriesMode"]

type SeriesMode = Literal["increase", "balance"]
type SeriesBucket = Literal["hour", "day"]


@dataclass(frozen=True, slots=True)
class FieldHourTotals:
    """Движение поля за час: сумма прибавок, сумма убавок по модулю и число изменений.

    Учитываются только строки журнала `change` с числовой разницей: `initial` и `correction`
    в прирост не входят, у `removed` разницы нет.
    """

    increase: Decimal
    decrease: Decimal
    changes: int


@dataclass(frozen=True, slots=True)
class FieldBalance:
    """Остаток поля на аккаунтах одного `standing` в момент среза.

    `accounts` — аккаунты с прочитанным числовым значением; пустые и битые значения не входят.
    """

    standing: str
    accounts: int
    total: Decimal
    minimum: Decimal
    maximum: Decimal


@dataclass(frozen=True, slots=True)
class FieldSeriesPoint:
    """Точка ряда `space.fields.series`.

    `value` — главное число точки: в режиме `increase` прирост минус убыль за интервал, в режиме
    `balance` сумма остатков всех аккаунтов. `None` значит, что за интервал нет пересчитанного часа
    или среза, это не ноль.

    В режиме `increase` заполнены `increase`, `decrease` и `changes`. В режиме `balance` заполнены
    `accounts`, `standings` (разрез по `standing`) и `taken_at`, время использованного среза.
    """

    start: datetime
    value: Decimal | None
    increase: Decimal | None = None
    decrease: Decimal | None = None
    changes: int | None = None
    accounts: int | None = None
    standings: tuple[FieldBalance, ...] = ()
    taken_at: datetime | None = None
