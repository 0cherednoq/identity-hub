"""Значения доступов для страницы и карточки аккаунта."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from identity_hub._space import SpaceBase
from identity_hub.domain.credentials import access_state
from identity_hub.errors import NotFound, ValidationFailed
from identity_hub.formats import BrowserSession
from identity_hub.read.cards import Credential
from identity_hub.service import Service
from identity_hub.store.base import CredentialRow, SessionAccessRow

__all__ = ["AccessDetail", "AccessSummary", "CredentialAccess", "SessionAccess", "SessionSummary"]


@dataclass(frozen=True, slots=True)
class CredentialAccess:
    record: Credential
    state: str
    value: dict[str, Any] = field(repr=False)


@dataclass(frozen=True, slots=True)
class SessionSummary:
    slot: str
    state: str
    expires_at: datetime | None
    cookie_count: int | None


@dataclass(frozen=True, slots=True)
class SessionAccess:
    id: UUID
    slot: str
    state: str
    expires_at: datetime | None
    value: dict[str, Any] = field(repr=False)


@dataclass(frozen=True, slots=True)
class AccessSummary:
    credential: CredentialAccess | None
    login: Any = field(repr=False)
    password: Any = field(repr=False)
    credential_count: int
    sessions: tuple[SessionSummary, ...]


@dataclass(frozen=True, slots=True)
class AccessDetail:
    credentials: tuple[CredentialAccess, ...]
    sessions: tuple[SessionAccess, ...]


def _credential(row: CredentialRow, value: dict[str, Any], now: datetime) -> CredentialAccess:
    state = access_state(row.lifecycle, row.expires_at, row.last_verified_at, row.last_rejected_at, now)
    return CredentialAccess(Credential.from_row(row, now), state, value)


def _session_state(row: SessionAccessRow, now: datetime) -> str:
    return access_state(row.status, row.expires_at, row.last_verified_at, row.last_rejected_at, now)


class AccessMixin(SpaceBase):
    async def _access_page(self, ids: Sequence[UUID]) -> dict[UUID, AccessSummary]:
        identity_ids = tuple(dict.fromkeys(ids))
        if len(identity_ids) > 500:
            raise ValidationFailed("access_page: до 500 аккаунтов")
        if not identity_ids:
            return {}
        async with self._tx(own=True) as tx:
            credentials = await tx.access_credentials_page(identity_ids)
            sessions = await tx.access_sessions(identity_ids, include_values=False)
        services: dict[str, Service[Any, Any] | None] = {}
        for name in dict.fromkeys(page.service for page in credentials.values()):
            try:
                services[name] = await self.hub._resolve_service(name, include_disabled=True)
            except NotFound:
                services[name] = None
        result = {}
        for identity_id, page in credentials.items():
            service = services[page.service]
            credential = _credential(*page.selected, page.now) if page.selected else None
            value = credential.value if credential else {}
            session_summaries = []
            for row in sessions.get(identity_id, ()):
                count = None
                if service is not None:
                    try:
                        if issubclass(service.session_schema(row.slot), BrowserSession):
                            count = row.cookie_count
                    except ValidationFailed:
                        pass  # Слот мог быть удалён из декларации сервиса.
                session_summaries.append(
                    SessionSummary(row.slot, _session_state(row, page.now), row.expires_at, count)
                )
            result[identity_id] = AccessSummary(
                credential,
                value.get(service.login_field) if service and service.login_field is not None else None,
                value.get(service.password_field) if service and service.password_field is not None else None,
                page.count,
                tuple(session_summaries),
            )
        return result

    async def _access_detail(self, identity_id: UUID) -> AccessDetail:
        async with self._tx(own=True) as tx:
            await self._identity(tx, identity_id)
            credentials = await tx.access_credential_values(identity_id)
            sessions = await tx.access_sessions((identity_id,), include_values=True)
            now = await tx.now()
        records = []
        for row in sessions.get(identity_id, ()):
            assert row.value is not None
            records.append(
                SessionAccess(row.id, row.slot, _session_state(row, now), row.expires_at, row.value)
            )
        return AccessDetail(tuple(_credential(row, value, now) for row, value in credentials), tuple(records))
