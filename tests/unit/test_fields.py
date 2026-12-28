"""Обход схем и проверки объявления каталога."""

import json
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

import pytest
from pydantic import BaseModel, Field, SecretBytes, SecretStr, create_model

from identity_hub import DataField, DataNamespace, FieldCatalog, Service, ValidationFailed


class Mode(StrEnum):
    ACTIVE = "active"


class Wallet(BaseModel):
    coins: Annotated[int, DataField("Монетки", unit="шт.", aggregate={"sum"}, history=True)]
    ratio: float
    balance: Decimal
    name: Annotated[str, DataField("Имя", history=True), Field(max_length=256, title="Запасная")]
    mode: Mode
    kind: Literal["personal", "shared"]
    active: Annotated[bool, DataField("Включён")] | None
    day: date
    changed: datetime
    values: list[int]
    details: dict[str, int]
    password: SecretStr | None
    token: SecretBytes


class Node(BaseModel):
    wallet: Wallet | None = Field(title="Кошелёк")
    next: "Node | None" = None


def test_catalog_walks_models_and_serializes_fields() -> None:
    service = Service(name="farm", title="Ферма", profile=Node, data={"farm.wallet": DataNamespace(Wallet)})
    catalog = service.fields
    assert catalog is service.fields
    assert catalog["profile.wallet"].title == "Кошелёк"
    assert catalog["profile.next"].kind == "object"
    assert "profile.next.wallet" not in catalog
    prefix = "data.farm.wallet."
    assert {
        key.removeprefix(prefix): item.kind for key, item in catalog.items() if key.startswith(prefix)
    } == {
        "coins": "integer",
        "ratio": "number",
        "balance": "decimal",
        "name": "text",
        "mode": "enum",
        "kind": "enum",
        "active": "bool",
        "day": "date",
        "changed": "datetime",
        "values": "list",
        "details": "object",
    }
    coins = catalog[prefix + "coins"]
    assert (coins.namespace, coins.path, coins.title, coins.unit) == (
        "farm.wallet",
        ("coins",),
        "Монетки",
        "шт.",
    )
    assert catalog[prefix + "name"].title == "Имя"
    assert catalog[prefix + "active"].title == "Включён"
    assert catalog[prefix + "ratio"].title == "ratio"
    assert catalog[prefix + "mode"].choices == ("active",)
    assert catalog["lifecycle"].choices
    assert next(row for row in json.loads(json.dumps(catalog.to_json())) if row["key"] == coins.key)[
        "aggregate"
    ] == ["sum"]
    with pytest.raises(ValidationFailed, match=coins.key):
        FieldCatalog([coins, coins])


@pytest.mark.parametrize(
    ("annotation", "metadata"),
    [
        (str, DataField("Поле", aggregate={"sum"})),
        (list[int], DataField("Поле", history=True)),
        (str, DataField("Поле", history=True)),
    ],
)
def test_invalid_field_metadata(annotation, metadata) -> None:
    model = create_model("Profile", value=(Annotated[annotation, metadata], ...))
    with pytest.raises(ValidationFailed, match=r"profile\.value"):
        Service(name="farm", title="Ферма", profile=model)


def test_invalid_namespace() -> None:
    with pytest.raises(ValidationFailed, match="Farm"):
        Service(name="farm", title="Ферма", data={"Farm": Wallet})


def test_dotted_namespace_cannot_mask_a_nested_key() -> None:
    with pytest.raises(ValidationFailed, match=r"data\.farm\.wallet\.coins"):
        Service(name="farm", title="Ферма", data={"farm": Node, "farm.wallet": Wallet})
