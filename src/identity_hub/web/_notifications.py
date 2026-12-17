"""Настройка уведомлений и журнал их доставки."""

from datetime import datetime
from typing import Any
from uuid import UUID

from litestar import Request, Router, delete, get, patch, post
from litestar.exceptions import ValidationException
from litestar.params import FromPath, FromQuery, JSONBody
from pydantic import SecretStr

from identity_hub import IdentityHub
from identity_hub.enums import Severity
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs, validation_response
from identity_hub.web._integration_models import (
    EnabledRequest,
    IntegrationCreatedResponse,
    IntegrationRequest,
)
from identity_hub.web._notification_models import (
    NotificationChannelResponse,
    NotificationDeliveryPageResponse,
    NotificationRuleResponse,
)
from identity_hub.web._section_models import before_cursor


class TelegramChannelCreateRequest(IntegrationRequest):
    title: str
    bot_token: SecretStr
    chat_id: int | str
    thread_id: int | None = None


class TelegramChannelPatchRequest(IntegrationRequest):
    title: str | None = None
    bot_token: SecretStr | None = None
    chat_id: int | str | None = None
    thread_id: int | None = None


class NotificationRuleCreateRequest(IntegrationRequest):
    name: str
    channel_id: UUID
    event_types: list[str]
    min_severity: Severity = Severity.WARNING
    filter: dict[str, Any] | None = None
    digest_seconds: int | None = None
    template: str | None = None


class NotificationRulePatchRequest(IntegrationRequest):
    name: str = ""
    enabled: bool = True
    event_types: tuple[str, ...] = ()
    min_severity: Severity = Severity.WARNING
    filter: dict[str, Any] | None = None
    digest_seconds: int | None = None
    template: str | None = None


class TelegramTestRequest(IntegrationRequest):
    text: str


def notifications_routes(hub: IdentityHub, auth: Auth) -> Router:
    read_errors = error_specs(401, 403, 404, 500)
    write_errors = error_specs(401, 403, 404, 409, 422, 500)

    @get("/channels", responses=read_errors)
    async def notification_channels(
        request: Request[Any, Any, Any], space: FromPath[str]
    ) -> list[NotificationChannelResponse]:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        return [
            NotificationChannelResponse.model_validate(item) for item in await handle.notifications.channels()
        ]

    @post("/channels", responses=write_errors)
    async def create_notification_channel(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[TelegramChannelCreateRequest]
    ) -> IntegrationCreatedResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        channel = await handle.notifications.create_telegram_channel(
            data.title, bot_token=data.bot_token, chat_id=data.chat_id, thread_id=data.thread_id
        )
        await handle.admin.record_integration(
            "create", "notification_channel", str(channel.id), actor=principal.name, reason="Команда HTTP API"
        )
        return IntegrationCreatedResponse(id=channel.id)

    @patch("/channels/{id:uuid}", status_code=204, responses=write_errors)
    async def update_notification_channel(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[TelegramChannelPatchRequest],
    ) -> None:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.notifications.update_telegram_channel(id, **data.model_dump(exclude_unset=True))
        await handle.admin.record_integration(
            "update", "notification_channel", str(id), actor=principal.name, reason="Команда HTTP API"
        )

    @post("/channels/{id:uuid}/enabled", status_code=204, responses=write_errors)
    async def enable_notification_channel(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[EnabledRequest],
    ) -> None:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.notifications.update_telegram_channel(id, enabled=data.enabled)
        await handle.admin.record_integration(
            "enable" if data.enabled else "disable",
            "notification_channel",
            str(id),
            actor=principal.name,
            reason="Команда HTTP API",
        )

    @post("/channels/{id:uuid}/test", status_code=204, responses=write_errors)
    async def test_notification_channel(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[TelegramTestRequest],
    ) -> None:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.notifications.send_test(id, data.text)
        await handle.admin.record_integration(
            "test",
            "notification_channel",
            str(id),
            actor=principal.name,
            reason="Команда HTTP API",
            outcome="sent",
        )

    @get("/rules", responses=read_errors)
    async def notification_rules(
        request: Request[Any, Any, Any], space: FromPath[str]
    ) -> list[NotificationRuleResponse]:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        return [NotificationRuleResponse.model_validate(item) for item in await handle.notifications.rules()]

    @post("/rules", responses=write_errors)
    async def create_notification_rule(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[NotificationRuleCreateRequest]
    ) -> IntegrationCreatedResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        rule = await handle.notifications.create_rule(
            name=data.name,
            channel_id=data.channel_id,
            event_types=data.event_types,
            min_severity=data.min_severity,
            filter=data.filter,
            digest_seconds=data.digest_seconds,
            template=data.template,
            created_by=principal.name,
        )
        await handle.admin.record_integration(
            "create", "notification_rule", str(rule.id), actor=principal.name, reason="Команда HTTP API"
        )
        return IntegrationCreatedResponse(id=rule.id)

    @patch("/rules/{id:uuid}", status_code=204, responses=write_errors)
    async def update_notification_rule(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[NotificationRulePatchRequest],
    ) -> None:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.notifications.update_rule(id, **data.model_dump(exclude_unset=True))
        await handle.admin.record_integration(
            "update", "notification_rule", str(id), actor=principal.name, reason="Команда HTTP API"
        )

    @delete("/rules/{id:uuid}", responses=write_errors)
    async def delete_notification_rule(
        request: Request[Any, Any, Any], space: FromPath[str], id: FromPath[UUID]
    ) -> None:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.notifications.delete_rule(id)
        await handle.admin.record_integration(
            "delete", "notification_rule", str(id), actor=principal.name, reason="Команда HTTP API"
        )

    @get("/deliveries", responses=error_specs(401, 403, 404, 422, 500))
    async def notification_deliveries(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        limit: FromQuery[int] = 50,
        before_at: FromQuery[datetime | None] = None,
        before_id: FromQuery[int | None] = None,
    ) -> NotificationDeliveryPageResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        center = await handle.admin.delivery_center(
            notification_limit=limit, notification_before=before_cursor(before_at, before_id)
        )
        return NotificationDeliveryPageResponse.model_validate(center.notifications)

    @post("/deliveries/{id:int}/retry", status_code=204, responses=write_errors)
    async def retry_notification_delivery(
        request: Request[Any, Any, Any], space: FromPath[str], id: FromPath[int]
    ) -> None:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.notifications.retry(id)
        await handle.admin.record_integration(
            "retry_notification", "delivery", str(id), actor=principal.name, reason="Команда HTTP API"
        )

    return Router(
        "/v1/spaces/{space:str}/notifications",
        route_handlers=[
            notification_channels,
            create_notification_channel,
            update_notification_channel,
            enable_notification_channel,
            test_notification_channel,
            notification_rules,
            create_notification_rule,
            update_notification_rule,
            delete_notification_rule,
            notification_deliveries,
            retry_notification_delivery,
        ],
        tags=["notifications"],
        exception_handlers={ValidationException: validation_response},
    )
