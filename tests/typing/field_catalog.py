"""Типы каталога и чтения данных."""

from datetime import datetime
from decimal import Decimal
from typing import assert_type
from uuid import UUID

from pydantic import BaseModel

from identity_hub import FieldBalance, FieldCatalog, FieldSeriesPoint, SpaceHandle
from identity_hub.identity_data import DataRecord


class Wallet(BaseModel):
    coins: int


async def catalog_and_data(space: SpaceHandle, identity_id: UUID) -> None:
    assert_type(await space.fields.catalog("farm"), FieldCatalog)
    assert_type(await space.data.load(identity_id, "farm.wallet", Wallet), DataRecord[Wallet] | None)


async def field_series(space: SpaceHandle, start: datetime, end: datetime) -> None:
    points = await space.fields.series(
        "farm", "data.wallet.coins", mode="balance", start=start, end=end, bucket="day"
    )
    assert_type(points, list[FieldSeriesPoint])
    assert_type(points[0].value, Decimal | None)
    assert_type(points[0].standings, tuple[FieldBalance, ...])
    assert_type(await space.fields.rebuild_hours(start=start, end=end), int)
