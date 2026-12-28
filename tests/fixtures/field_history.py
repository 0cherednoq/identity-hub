"""Сервис с историей полей профиля, атрибутов и данных для проверок журнала."""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, Field, SecretStr

from identity_hub import DataField, DataNamespace, IdentityHub, Service


class LedgerProfile(BaseModel):
    nickname: Annotated[str | None, DataField("Ник", history=True), Field(max_length=64)] = None
    level: Annotated[int, DataField("Уровень", history=True)] = 0
    city: str | None = None
    token: Annotated[SecretStr | None, DataField("Токен", history=True)] = None


class LedgerAttributes(BaseModel):
    rating: Annotated[Decimal | None, DataField("Рейтинг", history=True)] = None
    region: str = "eu"


class LedgerWallet(BaseModel):
    coins: Annotated[int, DataField("Монеты", history=True)] = 0


LEDGER = Service(
    name="ledger",
    title="Учёт",
    profile=LedgerProfile,
    attributes=LedgerAttributes,
    data={"ledger.wallet": DataNamespace(LedgerWallet)},
)
NICKNAME = "profile.nickname"
LEVEL = "profile.level"
RATING = "attributes.rating"
COINS = "data.ledger.wallet.coins"


async def register_ledger(hub: IdentityHub) -> None:
    hub.register_service(LEDGER)
    await hub.start()
