"""Объявленный кошелёк для проверок журнала и гонок."""

from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import Base64Bytes, BaseModel, Field, SecretBytes, SecretStr

from identity_hub import DataField, DataNamespace, IdentityCreate, Service, SpaceHandle


class Details(BaseModel):
    level: Annotated[int, DataField("Уровень", history=True)] = 0
    label: Annotated[str, DataField("Метка", history=True), Field(max_length=30)] = ""


class Wallet(BaseModel):
    coins: Annotated[int, DataField("Монеты", history=True), Field(ge=0)] = 0
    balance: Annotated[Decimal, DataField("Баланс", history=True)] = Decimal("0.00")
    details: Details = Field(default_factory=lambda: Details(label="default"))
    count: int = 0
    optional: Annotated[int | None, DataField("Остаток", history=True)] = None
    secret: Annotated[SecretStr, DataField("Секрет", history=True)] = SecretStr("hidden")
    secret_bytes: Annotated[SecretBytes, DataField("Секрет", history=True)] = SecretBytes(b"hidden")
    binary: bytes = b"\x00\xff"
    encoded: Base64Bytes = b"\x00\xff"


NAMESPACE = "farm.wallet"
COINS = "data.farm.wallet.coins"
BALANCE = "data.farm.wallet.balance"


async def create_wallet(space: SpaceHandle) -> UUID:
    service = Service(
        name="wallet", title="Кошелёк", data={NAMESPACE: DataNamespace(Wallet, version=2)}, max_holders=3
    )
    space.hub.register_service(service)
    await space.hub.start()
    identity = await space.identities.create(
        IdentityCreate(service=service, external_ref="wallet", lifecycle="ready", sessions={"default": {}}),
        actor="test",
    )
    return identity.id
