"""Модели ответов раздела вебхуков."""

from datetime import datetime
from typing import Any
from uuid import UUID

from identity_hub.web._section_models import SectionResponse


class WebhookEndpointResponse(SectionResponse):
    id: UUID
    masked_target: str
    description: str | None
    event_types: tuple[str, ...]
    filter: dict[str, Any]
    min_severity: str
    enabled: bool
    disabled_reason: str | None
    failure_streak: int
    created_at: datetime
    ordered: bool = False
    blocked: int = 0


class WebhookDeliveryResponse(SectionResponse):
    id: int
    endpoint_id: UUID
    event_id: UUID
    status: str
    attempt: int
    next_attempt_at: datetime
    response_code: int | None
    response_ms: int | None
    has_error: bool
    error_summary: str | None
    created_at: datetime
    delivered_at: datetime | None


class WebhookDeliveryPageResponse(SectionResponse):
    items: tuple[WebhookDeliveryResponse, ...]
    next_before: tuple[datetime, int] | None
