"""Модели ответов раздела уведомлений."""

from datetime import datetime
from typing import Any
from uuid import UUID

from identity_hub.enums import Severity
from identity_hub.web._section_models import SectionResponse


class NotificationChannelResponse(SectionResponse):
    id: UUID
    title: str
    chat_id: int | str
    thread_id: int | None
    enabled: bool
    created_at: datetime


class NotificationRuleResponse(SectionResponse):
    id: UUID
    channel_id: UUID
    name: str
    enabled: bool
    event_types: tuple[str, ...]
    min_severity: Severity
    filter: dict[str, Any]
    digest_seconds: int | None
    template: str | None
    created_by: str
    updated_at: datetime


class NotificationDeliveryResponse(SectionResponse):
    id: int
    rule_id: UUID
    rule_name: str
    channel_id: UUID
    channel_title: str
    event_ids: tuple[UUID, ...]
    event_count: int
    status: str
    attempt: int
    scheduled_at: datetime
    sent_at: datetime | None
    has_error: bool
    error_summary: str | None


class NotificationDeliveryPageResponse(SectionResponse):
    items: tuple[NotificationDeliveryResponse, ...]
    next_before: tuple[datetime, int] | None
