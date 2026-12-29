"""Модели HTTP-раздела прокси и общие модели списка прокси для разделов `proxies` и `geo`."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from identity_hub.api.proxies import ProxyCreate, ProxyCreated, ProxyCreateManyResult
from identity_hub.enums import ProxyStatus
from identity_hub.errors import ValidationFailed
from identity_hub.proxy_rules import ProxyRules
from identity_hub.web._section_models import SectionResponse

# ------------------------------------------------------------------ проверка и запись списка


@dataclass(slots=True)
class ProxyListItem:
    """Строка списка: URL прокси, необязательные тип и страна (её человек задал или видел)."""

    url: str
    kind: str | None = None
    country: str | None = None
    country_source: str | None = None

    def to_item(self) -> str | ProxyCreate:
        if self.kind is None and self.country is None and self.country_source is None:
            return self.url
        try:
            return ProxyCreate.from_url(
                self.url, kind=self.kind, country=self.country, country_source=self.country_source
            )
        except ValidationFailed:
            # Ошибку разбора покажет проверка списка в своей строке.
            return self.url


@dataclass(slots=True)
class ProxyListRequest:
    """Явный `max_identities: null` снимает общий предел, без поля действует прежний предел 3."""

    group: str
    items: list[ProxyListItem]
    max_identities: int | None = 3

    def to_items(self) -> list[str | ProxyCreate]:
        return [item.to_item() for item in self.items]


@dataclass(slots=True)
class ProxyImportRequest(ProxyListRequest):
    on_conflict: Literal["fail", "skip"] = "fail"
    on_existing: Literal["update"] | None = None


@dataclass(frozen=True, slots=True)
class ProxyImportResponse:
    created: int
    updated: int
    skipped: int
    items: list[ProxyCreated]

    @classmethod
    def from_result(cls, result: ProxyCreateManyResult) -> ProxyImportResponse:
        return cls(len(result.created), len(result.updated), len(result.skipped), result.items)


# ------------------------------------------------------------------ запросы раздела


class ProxyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProxyUpdateRequest(ProxyRequest):
    """Незаданное поле не меняется, `null` очищает значение. Страна получает источник `manual`."""

    kind: str | None = None
    country: str | None = None
    username: str | None = None
    password: str | None = None


class ProxyEnabledRequest(ProxyRequest):
    """Выключение требует `reason`; `unbind` при выключении отвязывает аккаунты."""

    enabled: bool
    reason: str | None = None
    unbind: bool = False


class ProxyStatusRequest(ProxyRequest):
    status: ProxyStatus
    reason: str
    pin_for: timedelta | None = None


class ProxyGroupCreateRequest(ProxyRequest):
    name: str
    title: str | None = None
    access: list[str] | None = None
    provider_url: str | None = None
    default_kind: str | None = None


class ProxyGroupUpdateRequest(ProxyRequest):
    """Незаданное поле не меняется. `access: null` делает группу общей."""

    title: str = ""
    access: list[str] | None = None
    provider_url: str | None = None
    default_kind: str | None = None


class ProxyRulesSaveRequest(ProxyRequest):
    revision: Annotated[StrictInt, Field(ge=0)]
    rules: ProxyRules
    dry_run: bool = False


class ProxyReplaceDownRequest(ProxyRequest):
    dry_run: bool = False
    reason: str | None = None


class ProxyDeleteDownRequest(ProxyRequest):
    group: str | None = None


# ------------------------------------------------------------------ ответы раздела


class ProxyCardResponse(SectionResponse):
    """Прокси без логина и пароля, как в списке."""

    id: UUID
    group: str = Field(validation_alias="pool")
    scheme: str
    host: str
    port: int
    masked_url: str
    status: str
    enabled: bool
    disabled_reason: str | None
    disabled_by: str | None
    disabled_at: datetime | None
    kind: str | None
    country: str | None
    country_source: str | None
    error_score: float
    fail_streak: int
    next_check_at: datetime | None
    status_changed_at: datetime
    status_source: str
    checked_at: datetime | None
    last_check_success_at: datetime | None
    last_check_failure_at: datetime | None
    pinned_until: datetime | None
    pending_observation: str | None
    down_since: datetime | None
    resting_until: datetime | None
    max_identities: int | None
    bound_count: int
    reserved_count: int
    draining_count: int
    occupied_count: int
    available_capacity: int | None
    capacity_utilization: float | None
    capacity_accounting: str
    cleanup_pending_count: int
    in_lease_count: int
    created_at: datetime


class ProxyGroupLoadResponse(SectionResponse):
    group: str = Field(validation_alias="pool")
    proxies: int
    alive: int
    quarantined: int
    dead: int
    other: int
    disabled: int
    max_identities: int | None
    bound_count: int
    reserved_count: int
    draining_count: int
    occupied_count: int
    available_capacity: int | None
    utilization: float | None
    capacity_accounting: str
    cleanup_pending_count: int
    in_lease_count: int


class ProxyPageResponse(SectionResponse):
    items: tuple[ProxyCardResponse, ...]
    groups: tuple[ProxyGroupLoadResponse, ...] = Field(validation_alias="pools")
    next_before: tuple[datetime, UUID] | None


class ProxyBoundIdentityResponse(SectionResponse):
    identity_id: UUID
    service: str
    external_ref: str
    bound_at: datetime


class ProxyBindingHistoryResponse(SectionResponse):
    event_id: UUID
    identity_id: UUID | None
    service: str | None
    external_ref: str | None
    from_proxy_id: UUID | None
    to_proxy_id: UUID | None
    reason: str
    group: str = Field(validation_alias="pool")
    actor: str
    occurred_at: datetime


class ProxyBindingHistoryPageResponse(SectionResponse):
    items: tuple[ProxyBindingHistoryResponse, ...]
    next_before: tuple[datetime, UUID] | None


class ProxyDetailResponse(SectionResponse):
    """Карточка: адрес с логином и паролем, привязанные аккаунты и история привязок."""

    proxy: ProxyCardResponse
    url: str
    username: str | None
    password: str | None
    bound_identities: tuple[ProxyBoundIdentityResponse, ...]
    history: ProxyBindingHistoryPageResponse


class ProxyGroupResponse(SectionResponse):
    name: str
    title: str
    access: tuple[str, ...] | None
    provider_url: str | None
    default_kind: str | None
    capacity_accounting: str
    revision: int
    created_at: datetime | None
    updated_at: datetime | None


class ProxyRulesImpactResponse(SectionResponse):
    gain: int
    lose: int
    waiting: int
    missing_proxies: int
    free_slots: int | None


class ProxyRulesResponse(SectionResponse):
    """Итоговые правила и источник каждого блока: `pool` и `service` закрыты кодом."""

    rules: ProxyRules
    sources: dict[str, str]
    revision: int
    updated_by: str | None
    updated_at: datetime | None
    max_identities: int | None
    on_proxy_down: str | None
    impact: ProxyRulesImpactResponse | None


class ProxyReplacementChangeResponse(SectionResponse):
    identity_id: UUID
    from_proxy_id: UUID
    to_proxy_id: UUID


class ProxyReplacementResponse(SectionResponse):
    affected: int
    replaced: int
    kept: int
    free_slots: int | None
    after_hours: float | None
    oldest_down_since: datetime | None
    changes: tuple[ProxyReplacementChangeResponse, ...]
    dry_run: bool


class ProxyRejectionResponse(SectionResponse):
    id: UUID = Field(validation_alias="key")
    code: str
    message: str


class ProxyDeleteDownResponse(SectionResponse):
    deleted: tuple[UUID, ...] = Field(validation_alias="applied")
    rejected: tuple[ProxyRejectionResponse, ...]
