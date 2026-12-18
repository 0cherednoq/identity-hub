"""Приросты полей по часам из журнала, срезы остатков на начало часа и ряды (BN5.5).

Часы пересчитываются из `ih_field_changes` целиком: итоги часа заменяются, повтор даёт тот же
результат. Последние два часа пересчитываются при каждом запуске, потому что транзакция могла
начаться в прошлом часе, а закрепиться в текущем. Остаток прошлого часа восстановить нельзя:
срез снимается с текущих значений раз в час, а час без среза в ряду остаётся `None`.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from identity_hub._space import logger
from identity_hub.domain.field_aggregate import AggregateSpec, MeasureAction, MeasureResult
from identity_hub.domain.field_changes import NUMERIC_KINDS, decimal_add
from identity_hub.domain.field_series import (
    FieldBalance,
    FieldHourTotals,
    FieldSeriesPoint,
    SeriesBucket,
    SeriesMode,
)
from identity_hub.domain.fields import FieldInfo
from identity_hub.errors import ValidationFailed, describe_error
from identity_hub.rollups import BucketSize, bucket_start, next_bucket
from identity_hub.service import Service
from identity_hub.snapshots import snapshot_hour
from identity_hub.store.base import SearchFilter

if TYPE_CHECKING:
    from identity_hub._space import SpaceBase
    from identity_hub.hub import IdentityHub

__all__ = ["MAX_SERIES_POINTS", "FieldTotals", "read_series", "rebuild_hours"]

MAX_SERIES_POINTS = 1000
HOUR = timedelta(hours=1)
_MEASURES: tuple[MeasureAction, ...] = ("sum", "min", "max")


def _hour_after(moment: datetime) -> datetime:
    """Первое начало часа не раньше `moment`."""
    hour = snapshot_hour(moment)
    return hour if hour == moment else hour + HOUR


def tracked_fields(service: Service[Any, Any]) -> list[FieldInfo]:
    """Числовые поля сервиса с историей: у них считаются приросты и остатки."""
    return [field for field in service.fields.values() if field.history and field.kind in NUMERIC_KINDS]


class FieldTotals:
    """Фоновый пересчёт часов и срезов остатков; запускается насосом диспетчера."""

    def __init__(self, hub: IdentityHub, *, interval_seconds: float = 300) -> None:
        self.hub = hub
        self.interval_seconds = interval_seconds
        self._last_run: float | None = None
        self._sampled: dict[UUID, datetime] = {}

    async def run_due(self) -> int:
        """Пересчитать свежие часы всех пространств и снять срез, если в этом часе его ещё не было."""
        monotonic = self.hub.clock.monotonic()
        if self._last_run is not None and monotonic - self._last_run < self.interval_seconds:
            return 0
        now = await self.hub._store.current_time()
        hour = snapshot_hour(now)
        services: tuple[Service[Any, Any], ...] | None = None
        written = 0
        for ref in await self.hub._store.maintenance_spaces():
            space = self.hub.space(ref.slug, ref.title, space_id=ref.id)
            try:
                written += await self.refresh_hours(space, now)
                if self._sampled.get(ref.id) != hour:
                    if services is None:
                        services = await self.hub._active_services()
                    written += await self.capture(space, hour, services=services)
                    self._sampled[ref.id] = hour
            except Exception as exc:
                # сбой одного пространства не останавливает остальные; оно повторится на следующем запуске
                logger.error("итоги полей пространства %s не пересчитаны: %s", ref.slug, describe_error(exc))
        self._last_run = monotonic
        return written

    async def refresh_hours(self, space: SpaceBase, now: datetime) -> int:
        """Пересчитать часы от последнего пересчитанного (минус час) до текущего включительно.

        Первый запуск начинает с первой строки журнала. Часы старше срока хранения журнала
        не пересчитываются: строк за них уже нет. Пространство без журнала и без пересчитанных
        часов пропускается: истории у него нет, отмечать пустые часы незачем.
        """
        hour = snapshot_hour(now)
        retention = self.hub.retention
        oldest = min(_hour_after(now - min(retention.field_changes, retention.field_hours)), hour - HOUR)
        async with space._tx(own=True) as tx:
            last, first = await tx.field_hours_bounds()
            if last is None and first is None:
                return 0
            # последние два часа пересчитываются всегда, пропуск после простоя — целиком
            start = hour - HOUR
            if last is not None:
                start = min(start, last - HOUR)
            elif first is not None:
                start = min(start, snapshot_hour(first))
            return await tx.rebuild_field_hours(max(start, oldest), hour + HOUR)

    async def capture(
        self,
        space: SpaceBase,
        taken_at: datetime,
        *,
        services: Sequence[Service[Any, Any]],
        source: str = "scheduled",
    ) -> int:
        """Снять остатки числовых полей с историей по `standing` и записать срез `taken_at`."""
        written = 0
        for service in services:
            fields = tracked_fields(service)
            if not fields:
                continue
            spec = AggregateSpec(
                tuple((field, action) for field in fields for action in _MEASURES), "standing"
            )
            async with space._tx(own=True) as tx:
                aggregate = await tx.aggregate_fields(service.name, SearchFilter(), spec)
                samples: dict[str, list[FieldBalance]] = {field.key: [] for field in fields}
                for group in aggregate.groups:
                    if group.other or group.key is None:
                        continue
                    for index, field in enumerate(fields):
                        total, low, high = group.measures[index * 3 : index * 3 + 3]
                        if total.with_value:
                            samples[field.key].append(
                                FieldBalance(
                                    str(group.key),
                                    total.with_value,
                                    _decimal(total),
                                    _decimal(low),
                                    _decimal(high),
                                )
                            )
                written += await tx.save_field_samples(service.name, taken_at, samples, source=source)
        return written


def _decimal(result: MeasureResult) -> Decimal:
    value = result.value
    if not isinstance(value, Decimal):
        raise TypeError(f"ожидалось Decimal, получено {type(value).__name__}")
    return value


async def rebuild_hours(space: SpaceBase, *, start: datetime, end: datetime, force: bool) -> int:
    """Пересчитать часы `[start, end)` пространства из журнала; вернуть число строк итогов.

    Границы расширяются до целых часов, будущие часы не трогаются. Период старше срока хранения
    журнала (`Retention.field_changes`) требует `force=True`: строк за него уже нет, и пересчёт
    заменил бы прежние итоги меньшими.
    """
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        raise ValidationFailed("rebuild_hours: нужен непустой период со временем с часовым поясом")
    hub = space.hub
    now = await hub._store.current_time()
    first = snapshot_hour(start)
    last = min(_hour_after(end), snapshot_hour(now) + HOUR)
    if not force and first < now - hub.retention.field_changes:
        raise ValidationFailed(
            "rebuild_hours: период старше срока хранения журнала полей; передайте force=True, "
            "если итоги нужно заменить тем, что осталось в журнале"
        )
    if first >= last:
        return 0
    async with space._tx(own=True) as tx:
        return await tx.rebuild_field_hours(first, last)


async def read_series(
    space: SpaceBase,
    service: str,
    field: str,
    *,
    mode: SeriesMode,
    start: datetime,
    end: datetime,
    bucket: SeriesBucket,
) -> list[FieldSeriesPoint]:
    """Ряд прироста или остатка поля по часам или суткам пространства."""
    if mode not in ("increase", "balance"):
        raise ValidationFailed("mode: increase или balance")
    if bucket not in ("hour", "day"):
        raise ValidationFailed("bucket: hour или day")
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        raise ValidationFailed("series: нужен непустой период со временем с часовым поясом")
    scope = await space.hub.resolve_service(service)
    info = scope.fields.get(field)
    if info is None:
        raise ValidationFailed(f"{field}: поля нет в каталоге сервиса {scope.name}")
    if not info.history:
        raise ValidationFailed(f"{field}: история поля не ведётся; включите DataField(history=True)")
    if info.kind not in NUMERIC_KINDS:
        raise ValidationFailed(f"{field}: ряд строится только для числовых полей")
    timezone = (await space.ref()).timezone
    size = BucketSize.HOUR if bucket == "hour" else BucketSize.DAY
    starts: list[datetime] = []
    cursor = bucket_start(start, size, timezone)
    while cursor < end:
        if len(starts) == MAX_SERIES_POINTS:
            raise ValidationFailed(f"series: не больше {MAX_SERIES_POINTS} точек; сузьте период")
        starts.append(cursor)
        cursor = next_bucket(cursor, size, timezone)
    ends = [*starts[1:], cursor]
    async with space._tx(own=True) as tx:
        if mode == "increase":
            hours = await tx.read_field_hours(scope.name, field, starts[0], cursor)
        else:
            # срез на конец последних суток — начало следующих, он тоже нужен
            samples = await tx.read_field_samples(scope.name, field, starts[0], cursor + HOUR)
    if mode == "increase":
        moments = sorted(hours)
        return [
            _increase_point(
                left,
                [hours[hour] for hour in moments[bisect_left(moments, left) : bisect_left(moments, right)]],
            )
            for left, right in zip(starts, ends, strict=True)
        ]
    if bucket == "hour":
        return [_balance_point(left, left, samples.get(left)) for left in starts]
    moments = sorted(samples)
    points = []
    for left, right in zip(starts, ends, strict=True):
        # остаток суток — значение на их конец: последний срез в (начало, конец]
        index = bisect_right(moments, right) - 1
        taken = moments[index] if index >= 0 and moments[index] > left else None
        points.append(_balance_point(left, taken, samples[taken] if taken is not None else None))
    return points


def _increase_point(left: datetime, covered: list[FieldHourTotals]) -> FieldSeriesPoint:
    if not covered:
        return FieldSeriesPoint(left, None)
    increase = decrease = Decimal(0)
    changes = 0
    for totals in covered:
        increase = decimal_add(increase, totals.increase)
        decrease = decimal_add(decrease, totals.decrease)
        changes += totals.changes
    return FieldSeriesPoint(
        left,
        decimal_add(increase, decrease.copy_negate()),
        increase=increase,
        decrease=decrease,
        changes=changes,
    )


def _balance_point(
    left: datetime, taken_at: datetime | None, balances: tuple[FieldBalance, ...] | None
) -> FieldSeriesPoint:
    if balances is None:
        return FieldSeriesPoint(left, None)
    total = Decimal(0)
    for balance in balances:
        total = decimal_add(total, balance.total)
    return FieldSeriesPoint(
        left,
        total,
        accounts=sum(balance.accounts for balance in balances),
        standings=balances,
        taken_at=taken_at,
    )
