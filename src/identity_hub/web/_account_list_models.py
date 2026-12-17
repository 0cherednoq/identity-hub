"""Модели HTTP списка и общий разбор его условий."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass, replace
from datetime import datetime
from typing import Any

from pydantic import TypeAdapter, ValidationError

from identity_hub import AccountFacets, AccountProjectionPage, AccountViewOptions, SpaceHandle
from identity_hub.domain.payloads import json_value
from identity_hub.domain.query import REGION_KEYS, SearchQuery, parse_query
from identity_hub.errors import ValidationFailed
from identity_hub.read.access import AccessSummary
from identity_hub.read.search import AccountSearchOptions
from identity_hub.web._catalog_models import CatalogFieldResponse

_OPTIONS = TypeAdapter(AccountSearchOptions)


@dataclass(slots=True)
class AccountConditions:
    service: str | None = None
    q: str = ""
    filters: dict[str, Any] = field(default_factory=dict)

    async def parse(self, handle: SpaceHandle) -> tuple[SearchQuery, AccountSearchOptions]:
        """Перевести условия HTTP в общий формат поиска библиотеки."""
        query = parse_query(self.q)
        if self.service is not None:
            await handle.hub.resolve_service(self.service)
            if query.services and self.service not in query.services:
                raise ValidationFailed("service противоречит строке поиска")
            query = replace(query, services=frozenset({self.service}))

        regions = query.regions.copy()
        profile = query.profile.copy()
        options = {}
        for key, value in self.filters.items():
            if key in REGION_KEYS:
                allowed = REGION_KEYS[key]
                if not isinstance(value, list) or any(
                    not isinstance(item, str) or item not in allowed for item in value
                ):
                    raise ValidationFailed(f"неизвестное значение фильтра {key}")
                if value:
                    selected = frozenset(value)
                    regions[key] = regions[key] & selected if key in regions else selected
            elif key.startswith("profile."):
                profile[key[8:]] = value
            elif key in AccountSearchOptions.__dataclass_fields__:
                options[key] = value
            else:
                raise ValidationFailed(f"неизвестный фильтр: {key}")
        try:
            parsed = _OPTIONS.validate_python(options)
        except ValidationError as exc:
            raise ValidationFailed(
                "Неверные условия поиска",
                [f"неверное значение фильтра {'.'.join(map(str, issue['loc']))}" for issue in exc.errors()],
            ) from None
        for key in options:
            value = getattr(parsed, key)
            if isinstance(value, datetime) and value.utcoffset() is None:
                raise ValidationFailed(f"фильтр {key}: укажите часовой пояс")
        return replace(query, regions=regions, profile=profile), parsed


@dataclass(slots=True)
class AccountQueryRequest(AccountConditions):
    sort: str | None = None
    desc: bool | None = None
    columns: list[str] | None = None
    limit: int = 50
    cursor: str | None = None
    count: bool = True


@dataclass(slots=True)
class AccountFacetsRequest(AccountConditions):
    blocks: list[str] = field(default_factory=list)
    timeout: float = 2.0


@dataclass(frozen=True, slots=True)
class FilterBlockResponse:
    key: str
    has_counts: bool


@dataclass(frozen=True, slots=True)
class ViewDefaultsResponse:
    columns: tuple[str, ...]
    blocks: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AccountViewOptionsResponse:
    columns: list[CatalogFieldResponse]
    blocks: list[FilterBlockResponse]
    defaults: ViewDefaultsResponse

    @classmethod
    def from_options(cls, options: AccountViewOptions) -> AccountViewOptionsResponse:
        return cls(
            [CatalogFieldResponse.from_info(field) for field in options.columns],
            [FilterBlockResponse(key, counted) for key, counted in options.blocks.items()],
            ViewDefaultsResponse(options.default_columns, options.default_blocks),
        )


@dataclass(frozen=True, slots=True)
class AccountQueryResponse:
    rows: list[dict[str, Any]]
    next_cursor: str | None
    total: int | None

    @classmethod
    def from_page(cls, page: AccountProjectionPage) -> AccountQueryResponse:
        return cls(
            [{key: _column_value(value) for key, value in row.items()} for row in page.rows],
            page.next_cursor,
            page.total,
        )


def _column_value(value: Any) -> Any:
    if isinstance(value, AccessSummary):
        return {
            "login": value.login,
            "password": value.password,
            "state": value.credential.state if value.credential is not None else None,
            "credential_count": value.credential_count,
            "sessions": [asdict(session) for session in value.sessions],
        }
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, tuple):
        return [_column_value(item) for item in value]
    if isinstance(value, bytes | dict | list):
        return json_value(value)
    return value


@dataclass(frozen=True, slots=True)
class AccountFacetsResponse:
    total: int
    blocks: dict[str, dict[str, int]] | None
    timed_out: bool

    @classmethod
    def from_facets(cls, facets: AccountFacets) -> AccountFacetsResponse:
        return cls(facets.total, facets.blocks, facets.timed_out)
