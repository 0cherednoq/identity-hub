"""Независимый от Prometheus хук метрик (ТЗ §10.2)."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from identity_hub.hub import IdentityHub

__all__ = [
    "Metric",
    "MetricsHook",
    "NullMetrics",
    "RecordingMetrics",
    "collect_gauges",
    "record_metric",
]


_BUILTIN_LABELS: dict[str, frozenset[str]] = {
    "identity_hub_delivery_queue": frozenset({"queue"}),
    "identity_hub_dispatcher_cursor_lag": frozenset({"consumer"}),
    "identity_hub_dispatcher_failure_attempts": frozenset({"consumer"}),
    "identity_hub_retention_held_events": frozenset({"consumer"}),
    "identity_hub_failures_total": frozenset({"space", "service", "scope", "reason"}),
    "identity_hub_lease_acquisition_seconds": frozenset({"space", "service", "pool", "status"}),
    "identity_hub_lease_duration_seconds": frozenset({"space", "service", "pool", "reason"}),
    "identity_hub_lease_empty_total": frozenset({"space", "service", "pool"}),
    "identity_hub_lease_wait_seconds": frozenset({"space", "service", "pool", "outcome"}),
    "identity_hub_operation_duration_seconds": frozenset({"space", "service", "operation", "status"}),
    "identity_hub_pool_available": frozenset({"space", "service", "pool"}),
    "identity_hub_proxy_slots": frozenset({"space", "group", "state"}),
    "identity_hub_proxy_cleanup_pending": frozenset({"space", "group"}),
}
_FORBIDDEN_LABELS = frozenset(
    {
        "identity_id",
        "lease_id",
        "event_id",
        "run_id",
        "external_ref",
        "proxy_id",
        "allocation_id",
        "binding_id",
    }
)


class MetricsHook(Protocol):
    def counter(self, name: str, value: float = 1, **labels: str) -> None: ...

    def gauge(self, name: str, value: float, **labels: str) -> None: ...

    def histogram(self, name: str, value: float, **labels: str) -> None: ...


class NullMetrics:
    def counter(self, name: str, value: float = 1, **labels: str) -> None:
        pass

    def gauge(self, name: str, value: float, **labels: str) -> None:
        pass

    def histogram(self, name: str, value: float, **labels: str) -> None:
        pass


@dataclass(frozen=True, slots=True)
class Metric:
    kind: str
    name: str
    value: float
    labels: dict[str, str]


@dataclass(slots=True)
class RecordingMetrics:
    """Простой hook для тестов и небольших приложений; не ограничивает выбор backend'а."""

    events: list[Metric] = field(default_factory=list)

    def counter(self, name: str, value: float = 1, **labels: str) -> None:
        self.events.append(Metric("counter", name, float(value), labels))

    def gauge(self, name: str, value: float, **labels: str) -> None:
        self.events.append(Metric("gauge", name, float(value), labels))

    def histogram(self, name: str, value: float, **labels: str) -> None:
        self.events.append(Metric("histogram", name, float(value), labels))


def record_metric(hook: MetricsHook, kind: str, name: str, value: float = 1, **labels: str) -> None:
    """Сбой пользовательского backend'а метрик не должен ломать доменную операцию."""
    if type(hook) is NullMetrics:
        return
    with contextlib.suppress(Exception):
        _validate_labels(name, labels)
        getattr(hook, kind)(name, value, **labels)


def _validate_labels(name: str, labels: dict[str, str]) -> None:
    if _FORBIDDEN_LABELS & labels.keys():
        raise ValueError("high-cardinality identity labels are forbidden")
    expected = _BUILTIN_LABELS.get(name)
    if expected is not None and labels.keys() != expected:
        raise ValueError(f"metric {name} labels must be {sorted(expected)}")
    if any(len(key) > 64 or len(value) > 128 for key, value in labels.items()):
        raise ValueError("metric labels are too long")


async def collect_gauges(hub: IdentityHub) -> None:
    """Sample operational gauges on explicit request from an external exporter."""
    snapshot = await hub._store.metrics_snapshot()
    hook = hub.metrics
    for consumer, lag in snapshot.cursor_lag.items():
        record_metric(hook, "gauge", "identity_hub_dispatcher_cursor_lag", lag, consumer=consumer)
    for queue, size in snapshot.delivery_queue.items():
        record_metric(hook, "gauge", "identity_hub_delivery_queue", size, queue=queue)
    for space in await hub._store.maintenance_spaces():
        async with hub._store.transaction(space) as tx:
            groups = await tx.proxy_pool_capacities()
        for group in groups:
            for state, value in (
                ("bound", group.bound_count),
                ("reserved", group.reserved_count),
                ("draining", group.draining_count),
                ("occupied", group.occupied_count),
            ):
                record_metric(
                    hook,
                    "gauge",
                    "identity_hub_proxy_slots",
                    value,
                    space=space.slug,
                    group=group.pool,
                    state=state,
                )
            record_metric(
                hook,
                "gauge",
                "identity_hub_proxy_cleanup_pending",
                group.cleanup_pending_count,
                space=space.slug,
                group=group.pool,
            )
