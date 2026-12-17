"""Настройка вебхуков и журнал их доставки."""

from datetime import datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from litestar import Request, Router, get, post, put
from litestar.exceptions import ValidationException
from litestar.params import FromPath, FromQuery, JSONBody
from pydantic import AnyHttpUrl, Field, SecretStr

from identity_hub import IdentityHub
from identity_hub.enums import Severity
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs, validation_response
from identity_hub.web._integration_models import (
    EnabledRequest,
    IntegrationCreatedResponse,
    IntegrationRequest,
)
from identity_hub.web._section_models import SectionResponse, before_cursor
from identity_hub.web._webhook_models import WebhookDeliveryPageResponse, WebhookEndpointResponse


class WebhookUpdateRequest(IntegrationRequest):
    url: AnyHttpUrl
    event_types: list[str]
    min_severity: Severity = Severity.INFO
    filter: dict[str, Any] | None = None
    description: str | None = None
    ordered: bool | None = None


class WebhookCreateRequest(WebhookUpdateRequest):
    secret: Annotated[SecretStr, Field(min_length=1)]
    ordered: bool = False


class WebhookEnabledRequest(EnabledRequest):
    reason: str | None = None


class WebhookRotateRequest(IntegrationRequest):
    secret: Annotated[SecretStr, Field(min_length=1)]
    overlap: timedelta = Field(default_factory=lambda: timedelta(hours=1))


class WebhookTestResponse(SectionResponse):
    response_code: int


def webhooks_routes(hub: IdentityHub, auth: Auth) -> Router:
    read_errors = error_specs(401, 403, 404, 422, 500)
    write_errors = error_specs(401, 403, 404, 409, 422, 500)

    @get("/endpoints", responses=error_specs(401, 403, 404, 500))
    async def webhook_endpoints(
        request: Request[Any, Any, Any], space: FromPath[str]
    ) -> list[WebhookEndpointResponse]:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        center = await handle.admin.delivery_center()
        return [WebhookEndpointResponse.model_validate(item) for item in center.webhook_endpoints]

    @post("/endpoints", responses=write_errors)
    async def create_webhook(
        request: Request[Any, Any, Any], space: FromPath[str], data: JSONBody[WebhookCreateRequest]
    ) -> IntegrationCreatedResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        endpoint = await handle.webhooks.create(
            url=str(data.url),
            event_types=data.event_types,
            secret=data.secret,
            min_severity=data.min_severity,
            filter=data.filter,
            description=data.description,
            ordered=data.ordered,
        )
        await handle.admin.record_integration(
            "create", "webhook_endpoint", str(endpoint.id), actor=principal.name, reason="Команда HTTP API"
        )
        return IntegrationCreatedResponse(id=endpoint.id)

    @put("/endpoints/{id:uuid}", status_code=204, responses=write_errors)
    async def update_webhook(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[WebhookUpdateRequest],
    ) -> None:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.webhooks.update(
            id,
            url=str(data.url),
            event_types=data.event_types,
            min_severity=data.min_severity,
            filter=data.filter,
            description=data.description,
            ordered=data.ordered,
        )
        await handle.admin.record_integration(
            "update", "webhook_endpoint", str(id), actor=principal.name, reason="Команда HTTP API"
        )

    @post("/endpoints/{id:uuid}/enabled", status_code=204, responses=write_errors)
    async def enable_webhook(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[WebhookEnabledRequest],
    ) -> None:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.webhooks.set_enabled(id, data.enabled, reason=data.reason)
        await handle.admin.record_integration(
            "enable" if data.enabled else "disable",
            "webhook_endpoint",
            str(id),
            actor=principal.name,
            reason="Команда HTTP API",
        )

    @post("/endpoints/{id:uuid}/test", status_code=200, responses=write_errors)
    async def test_webhook(
        request: Request[Any, Any, Any], space: FromPath[str], id: FromPath[UUID]
    ) -> WebhookTestResponse:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        status = await handle.webhooks.send_test(id)
        await handle.admin.record_integration(
            "test",
            "webhook_endpoint",
            str(id),
            actor=principal.name,
            reason="Команда HTTP API",
            outcome="sent",
        )
        return WebhookTestResponse(response_code=status)

    @post("/endpoints/{id:uuid}/rotate-secret", status_code=204, responses=write_errors)
    async def rotate_webhook_secret(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        id: FromPath[UUID],
        data: JSONBody[WebhookRotateRequest],
    ) -> None:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.webhooks.rotate_secret(id, data.secret, overlap=data.overlap)
        await handle.admin.record_integration(
            "rotate_secret", "webhook_endpoint", str(id), actor=principal.name, reason="Команда HTTP API"
        )

    @get("/deliveries", responses=read_errors)
    async def webhook_deliveries(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        limit: FromQuery[int] = 50,
        before_at: FromQuery[datetime | None] = None,
        before_id: FromQuery[int | None] = None,
    ) -> WebhookDeliveryPageResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        center = await handle.admin.delivery_center(
            webhook_limit=limit, webhook_before=before_cursor(before_at, before_id)
        )
        return WebhookDeliveryPageResponse.model_validate(center.webhook_deliveries)

    @post("/deliveries/{id:int}/retry", status_code=204, responses=write_errors)
    async def retry_webhook_delivery(
        request: Request[Any, Any, Any], space: FromPath[str], id: FromPath[int]
    ) -> None:
        principal = await require_principal(auth, request, "write", space=space)
        handle = await hub.spaces.get(space)
        await handle.webhooks.retry(id)
        await handle.admin.record_integration(
            "retry_webhook", "delivery", str(id), actor=principal.name, reason="Команда HTTP API"
        )

    return Router(
        "/v1/spaces/{space:str}/webhooks",
        route_handlers=[
            webhook_endpoints,
            create_webhook,
            update_webhook,
            enable_webhook,
            test_webhook,
            rotate_webhook_secret,
            webhook_deliveries,
            retry_webhook_delivery,
        ],
        tags=["webhooks"],
        exception_handlers={ValidationException: validation_response},
    )
