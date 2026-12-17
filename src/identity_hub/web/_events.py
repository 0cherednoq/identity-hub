"""Страница событий пространства и подробности события."""

from datetime import datetime
from typing import Any
from uuid import UUID

from litestar import Request, Router, get
from litestar.exceptions import ValidationException
from litestar.params import FromPath, FromQuery

from identity_hub import IdentityHub
from identity_hub.read.events import EventFilters
from identity_hub.web._auth import Auth, require_principal
from identity_hub.web._errors import error_specs, validation_response
from identity_hub.web._section_models import SectionResponse, before_cursor


class EventResponse(SectionResponse):
    event_id: UUID
    type: str
    group: str
    severity: str
    service: str | None
    identity_id: UUID | None
    proxy_id: UUID | None
    lease_id: UUID | None
    sequence: int | None
    actor: str
    summary: str
    data: dict[str, Any]
    external: bool
    occurred_at: datetime
    revision: int | None


class EventPageResponse(SectionResponse):
    items: tuple[EventResponse, ...]
    next_before: tuple[datetime, UUID] | None


def events_routes(hub: IdentityHub, auth: Auth) -> Router:
    @get("", responses=error_specs(401, 403, 404, 422, 500))
    async def event_page(
        request: Request[Any, Any, Any],
        space: FromPath[str],
        type: FromQuery[str | None] = None,
        group: FromQuery[str | None] = None,
        severity: FromQuery[str | None] = None,
        service: FromQuery[str | None] = None,
        identity_id: FromQuery[UUID | None] = None,
        proxy_id: FromQuery[UUID | None] = None,
        lease_id: FromQuery[UUID | None] = None,
        actor: FromQuery[str | None] = None,
        occurred_from: FromQuery[datetime | None] = None,
        occurred_to: FromQuery[datetime | None] = None,
        include_journal: FromQuery[bool] = False,
        limit: FromQuery[int] = 50,
        before_at: FromQuery[datetime | None] = None,
        before_id: FromQuery[UUID | None] = None,
    ) -> EventPageResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        page = await handle.admin.event_page(
            filters=EventFilters(
                type=type,
                group=group,
                severity=severity,
                service=service,
                identity_id=identity_id,
                proxy_id=proxy_id,
                lease_id=lease_id,
                actor=actor,
                occurred_from=occurred_from,
                occurred_to=occurred_to,
                include_journal=include_journal,
            ),
            limit=limit,
            before=before_cursor(before_at, before_id),
        )
        return EventPageResponse.model_validate(page)

    @get("/{id:uuid}", responses=error_specs(401, 403, 404, 500))
    async def event_detail(
        request: Request[Any, Any, Any], space: FromPath[str], id: FromPath[UUID]
    ) -> EventResponse:
        await require_principal(auth, request, "read", space=space)
        handle = await hub.spaces.get(space)
        return EventResponse.model_validate(await handle.admin.event_detail(id))

    return Router(
        "/v1/spaces/{space:str}/events",
        route_handlers=[event_page, event_detail],
        tags=["events"],
        exception_handlers={ValidationException: validation_response},
    )
