"""Модели HTTP итогов, истории и рядов полей."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from identity_hub import Measure
from identity_hub.web._account_list_models import AccountConditions
from identity_hub.web._section_models import SectionResponse


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MeasureRequest(_Request):
    field: str
    action: Literal["sum", "avg", "min", "max", "count"]


class FieldAggregateRequest(_Request):
    """Меры, группировка и условия отбора в формате `accounts/query`."""

    measures: list[MeasureRequest]
    group_by: str | None = None
    q: str = ""
    filters: dict[str, Any] = Field(default_factory=dict)

    def conditions(self, service: str) -> AccountConditions:
        return AccountConditions(service, self.q, self.filters)

    def to_measures(self) -> tuple[Measure, ...]:
        return tuple(Measure(item.field, item.action) for item in self.measures)


class RebuildHoursRequest(_Request):
    start: datetime
    end: datetime
    force: bool = False


class MeasureResultResponse(SectionResponse):
    value: Decimal | int | datetime | date | None
    with_value: int
    invalid: int


class AggregateGroupResponse(SectionResponse):
    key: str | bool | int | float | date | None
    accounts: int
    measures: tuple[MeasureResultResponse, ...]
    other: bool


class FieldAggregateResponse(SectionResponse):
    total: AggregateGroupResponse
    groups: tuple[AggregateGroupResponse, ...]


class FieldHistoryEntryResponse(SectionResponse):
    changed_at: datetime
    kind: Literal["initial", "change", "correction", "removed"]
    old: Decimal | str | None
    new: Decimal | str | None
    delta: Decimal | None
    actor: str
    lease_id: UUID | None
    reason: str | None


class FieldHistoryResponse(SectionResponse):
    items: tuple[FieldHistoryEntryResponse, ...]
    next_cursor: str | None


class FieldBalanceResponse(SectionResponse):
    standing: str
    accounts: int
    total: Decimal
    minimum: Decimal
    maximum: Decimal


class FieldSeriesPointResponse(SectionResponse):
    start: datetime
    value: Decimal | None
    increase: Decimal | None
    decrease: Decimal | None
    changes: int | None
    accounts: int | None
    standings: tuple[FieldBalanceResponse, ...]
    taken_at: datetime | None


class FieldSeriesResponse(SectionResponse):
    points: tuple[FieldSeriesPointResponse, ...]


class RebuildHoursResponse(SectionResponse):
    rows: int
