"""Модели HTTP-раздела видов списка аккаунтов."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import Field, StrictInt

from identity_hub import (
    SavedServiceView,
    SeriesWidget,
    ServiceView,
    TotalWidget,
    ViewCardBlock,
    ViewColumn,
    ViewConfig,
    ViewFilterTab,
    ViewPart,
    ViewSort,
    ViewSource,
    ViewWarningCode,
)
from identity_hub.web._catalog_models import CatalogFieldResponse
from identity_hub.web._section_models import SectionResponse


class ViewSaveRequest(ViewConfig):
    """Части вида для записи и ожидаемая ревизия. Незаданная часть остаётся сохранённой."""

    revision: Annotated[StrictInt, Field(ge=0)]

    def parts(self) -> ViewConfig:
        return ViewConfig.model_validate(self.model_dump(exclude={"revision"}, exclude_none=True))


class ViewWarningResponse(SectionResponse):
    part: ViewPart
    code: ViewWarningCode
    key: str
    aggregate: str | None


class SavedViewResponse(SectionResponse):
    """Ревизия сохранённого вида; 0 — вид ещё не сохраняли."""

    revision: int
    updated_by: str | None
    updated_at: datetime | None

    @classmethod
    def from_saved(cls, saved: SavedServiceView) -> SavedViewResponse:
        return cls(revision=saved.revision, updated_by=saved.updated_by, updated_at=saved.updated_at)


class ServiceViewResponse(SectionResponse):
    """Итоговый вид текущего пользователя, источник каждой части и предупреждения."""

    service: str
    columns: tuple[ViewColumn, ...]
    filters: tuple[ViewFilterTab, ...]
    sort: ViewSort | None
    card: tuple[ViewCardBlock, ...]
    widgets: tuple[Annotated[TotalWidget | SeriesWidget, Field(discriminator="type")], ...]
    sources: dict[ViewPart, ViewSource]
    warnings: list[ViewWarningResponse]
    fields: list[CatalogFieldResponse]
    shared: SavedViewResponse
    personal: SavedViewResponse

    @classmethod
    def from_view(cls, view: ServiceView) -> ServiceViewResponse:
        config = view.config
        personal = view.personal or SavedServiceView(view.service, None, ViewConfig())
        return cls(
            service=view.service,
            columns=config.columns or (),
            filters=config.filters or (),
            sort=config.sort,
            card=config.card or (),
            widgets=config.widgets or (),
            sources=dict(view.sources),
            warnings=[ViewWarningResponse.model_validate(warning) for warning in view.warnings],
            fields=[CatalogFieldResponse.from_info(field) for field in view.fields],
            shared=SavedViewResponse.from_saved(view.shared),
            personal=SavedViewResponse.from_saved(personal),
        )
