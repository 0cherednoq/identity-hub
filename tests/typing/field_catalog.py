"""Типы каталога и чтения данных."""

from typing import assert_type
from uuid import UUID

from pydantic import BaseModel

from identity_hub import FieldCatalog, SpaceHandle
from identity_hub.identity_data import DataRecord


class Wallet(BaseModel):
    coins: int


async def catalog_and_data(space: SpaceHandle, identity_id: UUID) -> None:
    assert_type(await space.fields.catalog("farm"), FieldCatalog)
    assert_type(await space.data.load(identity_id, "farm.wallet", Wallet), DataRecord[Wallet] | None)
