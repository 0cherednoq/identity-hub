"""Каталог событий v1 (ТЗ FR-13.2, FR-13.3), маски типов и очистка секретов (S-8)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, SecretBytes, SecretStr

from identity_hub.enums import Severity
from identity_hub.events._codes import EVENT_NAMES_0059

__all__ = [
    "CATALOG",
    "Event",
    "EventDraft",
    "EventSpec",
    "event_data",
    "matches",
    "matches_any",
    "severity_at_least",
    "spec_of",
]


@dataclass(frozen=True, slots=True)
class EventSpec:
    type: str
    group: str
    external: bool = True  # False — только журнал: не уходит диспетчеру (lease.*, operation.*)
    severity: Severity = Severity.INFO
    # меняет агрегат identity: первое такое событие команды поднимает его `revision` (D-205)
    aggregate: bool = False


def _specs() -> dict[str, EventSpec]:
    groups: dict[str, list[tuple[str, Severity]]] = {
        "identity": [
            ("identity.registered", Severity.INFO),
            ("identity.imported", Severity.INFO),
            ("identity.updated", Severity.INFO),
            ("identity.lifecycle.changed", Severity.INFO),
            ("identity.deleted", Severity.WARNING),
        ],
        "regions": [
            ("identity.standing.changed", Severity.INFO),
            ("identity.auth.changed", Severity.INFO),
            ("identity.verification.changed", Severity.INFO),
            ("identity.tier.reached", Severity.INFO),
            ("identity.tier.lost", Severity.WARNING),
            ("identity.requirement.added", Severity.WARNING),
            ("identity.requirement.resolved", Severity.INFO),
            ("identity.availability.changed", Severity.INFO),
            ("identity.state.overridden", Severity.WARNING),
            ("identity.state.unpinned", Severity.WARNING),
            ("identity.state.drift", Severity.WARNING),
        ],
        "login": [
            ("identity.login.succeeded", Severity.INFO),
            ("identity.login.failed", Severity.WARNING),
            ("identity.challenge.opened", Severity.WARNING),
            ("identity.challenge.answered", Severity.INFO),
            ("identity.challenge.expired", Severity.WARNING),
            ("identity.diagnostic.started", Severity.INFO),
        ],
        "secrets": [
            ("identity.credentials.updated", Severity.INFO),
            ("identity.session.updated", Severity.INFO),
            ("identity.linked", Severity.INFO),
            ("identity.unlinked", Severity.INFO),
        ],
        "proxy": [
            ("proxy.status.changed", Severity.INFO),
            ("proxy.binding.changed", Severity.INFO),
            ("proxy.binding.policy_reconciled", Severity.INFO),
            ("proxy.group.configured", Severity.INFO),
            ("proxy.reservation.created", Severity.INFO),
            ("proxy.reservation.confirmed", Severity.INFO),
            ("proxy.reservation.released", Severity.INFO),
            ("proxy.allocation.draining", Severity.INFO),
            ("proxy.allocation.released", Severity.INFO),
            ("proxy.pool.exhausted", Severity.CRITICAL),
            ("proxy.updated", Severity.INFO),  # сменили логин и пароль или группу
            ("proxy.deleted", Severity.WARNING),
            ("proxy.disabled", Severity.WARNING),  # оператор выключил прокси (D-224)
            ("proxy.enabled", Severity.INFO),
            # проверка не дала ответа о прокси: упал чекер или разом отказала вся группа
            ("proxy.checker.failed", Severity.WARNING),
        ],
        "pool": [
            ("pool.capacity.ok", Severity.INFO),
            ("pool.capacity.low", Severity.WARNING),
            ("pool.capacity.empty", Severity.CRITICAL),
            ("identity.quota.exhausted", Severity.INFO),
            ("worker.leases_lost", Severity.WARNING),
        ],
        "delivery": [("webhook.endpoint.disabled", Severity.CRITICAL)],
        "service": [
            ("service.definition.created", Severity.INFO),
            ("service.definition.updated", Severity.INFO),
            ("service.definition.enabled", Severity.INFO),
            ("service.definition.disabled", Severity.WARNING),
        ],
        "space": [("space.updated", Severity.INFO)],
        "admin": [
            ("admin.bulk.executed", Severity.INFO),
            ("admin.accounts.exported", Severity.INFO),
            ("admin.events.exported", Severity.INFO),
            ("admin.integration.changed", Severity.INFO),
            ("admin.import.changed", Severity.INFO),
        ],
    }
    journal = [
        "lease.acquired",
        "lease.released",
        "lease.failed",
        "lease.lost",
        "lease.expired",
        "lease.revoked",
        "lease.yield_requested",
        "operation.succeeded",
        "operation.failed",
        "session.saved",
        # колбэк подписчика не справился с событием за max_attempts попыток, событие пропущено
        "dispatcher.event.skipped",
    ]
    specs = {
        t: EventSpec(t, group, True, sev, aggregate=t.startswith("identity.") and t not in _NOT_AGGREGATE)
        for group, items in groups.items()
        for t, sev in items
    }
    specs |= {t: EventSpec(t, "journal", external=False, aggregate=t == "session.saved") for t in journal}
    return specs


# События identity без изменения агрегата.
_NOT_AGGREGATE = frozenset({"identity.quota.exhausted", "identity.state.drift"})


CATALOG: Mapping[str, EventSpec] = _specs()

# Keep decommissioned names decodable for the lifetime of the delivery journal.
EVENT_CODES: Mapping[str, int] = {name: code for code, name in enumerate(EVENT_NAMES_0059, 1)}
EVENT_NAMES: Mapping[int, str] = {code: name for name, code in EVENT_CODES.items()}


def spec_of(event_type: str) -> EventSpec:
    try:
        return CATALOG[event_type]
    except KeyError:
        raise ValueError(f"тип события {event_type!r} не входит в каталог") from None


# ---------------------------------------------------------------- маски и severity

_SEVERITY_RANK = {Severity.INFO: 0, Severity.WARNING: 1, Severity.CRITICAL: 2}


def severity_at_least(severity: str, minimum: str) -> bool:
    return _SEVERITY_RANK[Severity(severity)] >= _SEVERITY_RANK[Severity(minimum)]


def matches(pattern: str, event_type: str) -> bool:
    """`pool.capacity.*` — все типы с префиксом; `*` — все; иначе точное совпадение (FR-14.1)."""
    if pattern == "*":
        return True
    if pattern.endswith(".*"):
        return event_type.startswith(pattern[:-1])
    return pattern == event_type


def matches_any(patterns: Iterable[str], event_type: str) -> bool:
    return any(matches(p, event_type) for p in patterns)


def event_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Привести данные события к JSON."""
    return {str(key): _json_item(value) for key, value in data.items()}


def _json_item(value: Any) -> Any:
    if isinstance(value, Mapping):
        return event_data(value)
    if isinstance(value, list | tuple | set | frozenset):
        items = sorted(value, key=str) if isinstance(value, set | frozenset) else value
        return [_json_item(item) for item in items]
    if isinstance(value, Enum):
        return _json_item(value.value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, timedelta | UUID):
        return str(value)
    if isinstance(value, SecretStr | SecretBytes):
        return _json_item(value.get_secret_value())
    if isinstance(value, BaseModel):
        return event_data(dict(value))
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return f"<{type(value).__name__}>"


# ---------------------------------------------------------------- события


@dataclass(frozen=True, slots=True)
class EventDraft:
    """Событие до записи в ih_events: пространство, sequence и время проставляет хранилище."""

    type: str
    actor: str
    data: Mapping[str, Any] = field(default_factory=dict)
    severity: Severity | None = None  # None — из каталога
    service: str | None = None
    identity_id: UUID | None = None
    proxy_id: UUID | None = None
    lease_id: UUID | None = None

    def __post_init__(self) -> None:
        spec_of(self.type)

    @property
    def spec(self) -> EventSpec:
        return CATALOG[self.type]

    @property
    def effective_severity(self) -> Severity:
        return self.severity or self.spec.severity


@dataclass(frozen=True, slots=True)
class Event:
    """Событие из журнала (FR-13.2) — то, что получают потребители."""

    id: int
    event_id: UUID
    type: str
    severity: Severity
    occurred_at: datetime
    space: str
    service: str | None
    identity_id: UUID | None
    proxy_id: UUID | None
    lease_id: UUID | None
    sequence: int | None
    actor: str
    data: Mapping[str, Any]
    revision: int | None = None  # ревизия identity после команды (IMP-07); у событий до 0017 — None

    def to_dict(self) -> dict[str, Any]:
        """Тело вебхука и payload колбэков (без внутреннего `id`)."""
        return {
            "event_id": str(self.event_id),
            "type": self.type,
            "severity": str(self.severity),
            "occurred_at": self.occurred_at.isoformat(),
            "space": self.space,
            "service": self.service,
            "identity_id": str(self.identity_id) if self.identity_id else None,
            "proxy_id": str(self.proxy_id) if self.proxy_id else None,
            "lease_id": str(self.lease_id) if self.lease_id else None,
            "sequence": self.sequence,
            "revision": self.revision,
            "actor": self.actor,
            "data": dict(self.data),
        }
