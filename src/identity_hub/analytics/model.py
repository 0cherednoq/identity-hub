"""Pure interval and series rules for the optional collector and report client."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from identity_hub.events.catalog import EVENT_NAMES

type Window = Literal["24h", "7d"]
HOUR = timedelta(hours=1)
# Do not mix events and business facts, or count an old lease event twice.
SERIES: dict[int, str] = {
    code: "event." + name
    for code, name in EVENT_NAMES.items()
    if name not in {"lease.acquired", "lease.released"}
}
SERIES.update(
    {
        1001: "leases.acquired",
        1002: "leases.released",
        1003: "provider.succeeded",
        1004: "provider.failed",
        1005: "provider.cancelled",
    }
)
if len(SERIES) > 128 or max(EVENT_NAMES) >= 1000 or len(set(SERIES.values())) != len(SERIES):
    raise ValueError("Invalid hourly series registry")


@dataclass(frozen=True, slots=True)
class Scope:
    space_id: UUID
    service: str

    def __post_init__(self) -> None:
        if not self.service or len(self.service) > 64:
            raise ValueError("Expected a service name")


def floor_hour(at: datetime) -> datetime:
    if at.utcoffset() is None:
        raise ValueError("Expected a timezone-aware timestamp")
    return at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def first_full_hour(at: datetime) -> datetime:
    hour = floor_hour(at)
    return hour if hour == at else hour + HOUR


def hours(window: Window) -> int:
    if window not in ("24h", "7d"):
        raise ValueError("analytics_window must be 24h or 7d")
    return 24 if window == "24h" else 168


def intervals(now: datetime, window: Window) -> tuple[datetime, ...]:
    end = floor_hour(now)
    return tuple(end - offset * HOUR for offset in range(hours(window), 0, -1))


@dataclass(frozen=True, slots=True)
class Hour:
    start: datetime
    coverage: Literal["partial", "missing"]
    as_of: datetime | None
    counts: dict[str, int] | None


@dataclass(frozen=True, slots=True)
class Report:
    window: Window
    last_updated: datetime | None
    points: tuple[Hour, ...]


def report(
    window: Window, now: datetime, rows: list[tuple[datetime, datetime, int | None, int | None]]
) -> Report:
    grouped: dict[datetime, Hour] = {}
    for hour, as_of, code, count in rows:
        point = grouped.setdefault(hour, Hour(hour, "partial", as_of, {}))
        if code is not None and count is not None:
            assert point.counts is not None
            point.counts[SERIES[code]] = count
    points = tuple(grouped.get(hour, Hour(hour, "missing", None, None)) for hour in intervals(now, window))
    return Report(window, max((p.as_of for p in points if p.as_of is not None), default=None), points)
