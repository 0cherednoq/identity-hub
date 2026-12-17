"""Общие преобразования для моделей разделов HTTP API."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from identity_hub.errors import ValidationFailed


class SectionResponse(BaseModel):
    """Ответ с явным списком полей, заполняемый из read-модели."""

    model_config = ConfigDict(from_attributes=True)


def before_cursor[CursorId: (int, UUID)](
    before_at: datetime | None, before_id: CursorId | None
) -> tuple[datetime, CursorId] | None:
    if before_at is None and before_id is None:
        return None
    if before_at is None or before_id is None or before_at.utcoffset() is None:
        raise ValidationFailed("Передайте before_at с часовым поясом и before_id вместе")
    return before_at, before_id
