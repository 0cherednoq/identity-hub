"""Каталог и проверка объявленных документов на обоих хранилищах."""

import json
from uuid import uuid4

import pytest
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_hub import (
    DataNamespace,
    IdentityCreate,
    IdentityHub,
    RuntimeServiceCreate,
    RuntimeServiceDefinition,
    Service,
    ValidationFailed,
)
from identity_hub.domain.query import SearchQuery
from identity_hub.testing import MemoryStore

pytestmark = pytest.mark.conformance


class Wallet(BaseModel):
    coins: int = 0


class OtherWallet(Wallet):
    pass


class Config(BaseModel):
    pass


class Template:
    name = "wallet/v1"
    config_schema = Config

    def build(self, definition: RuntimeServiceDefinition) -> Service:
        return Service(
            name=definition.name,
            title=definition.title,
            url=definition.url,
            data={"farm.wallet": DataNamespace(Wallet, version=3), "other": Wallet},
        )


async def test_catalog_and_declared_data(
    backend_sessionmaker: async_sessionmaker[AsyncSession] | None,
) -> None:
    hub_under_test = IdentityHub(
        backend_sessionmaker,
        store=MemoryStore() if backend_sessionmaker is None else None,
        service_templates=[Template()],
    )
    await hub_under_test.start()
    space = hub_under_test.space(f"s-{uuid4().hex[:8]}", create=True)
    await hub_under_test.service_definitions.ensure(
        RuntimeServiceCreate(name="farm", title="Ферма", url=None, template="wallet/v1"),
        actor="test",
        idempotency_key="wallet:1",
    )
    catalog = await space.fields.catalog("farm")
    field = catalog["data.farm.wallet.coins"]
    assert catalog is await space.fields.catalog("farm")
    assert field.path == ("coins",)
    descriptor = next(item for item in await hub_under_test.service_catalog() if item.name == "farm")
    assert field in descriptor.fields
    assert descriptor.schemas
    assert json.loads(json.dumps(catalog.to_json()))

    identity = await space.identities.create(IdentityCreate(service="farm", external_ref="1"), actor="test")
    namespace = "farm.wallet"
    with pytest.raises(ValidationFailed, match=r"farm\.wallet"):
        await space.data.load(identity.id, namespace, OtherWallet)
    with pytest.raises(ValidationFailed, match=r"farm\.wallet"):
        await space.data.save(identity.id, namespace, OtherWallet(), expected_version=None)
    with pytest.raises(ValidationFailed, match="верс"):
        await space.data.save(identity.id, namespace, Wallet(), expected_version=None, schema_version=1)
    assert await space.data.load(identity.id, namespace, Wallet) is None
    assert await space.data.save(identity.id, namespace, Wallet(coins=5), expected_version=None) == 1
    record = await space.data.load(identity.id, namespace, Wallet)
    assert record is not None
    assert (record.schema_version, record.value.coins) == (3, 5)
    with pytest.raises(ValidationFailed, match="верс"):
        await space.data.load(identity.id, namespace, Wallet, schema_version=1)

    await space.data.save(identity.id, "other", Wallet(), expected_version=None)
    shorthand = await space.data.load(identity.id, "other", Wallet)
    assert shorthand is not None and shorthand.schema_version == 1
    await space.data.save(identity.id, "legacy", OtherWallet(), expected_version=None, schema_version=7)
    legacy = await space.data.load(identity.id, "legacy", OtherWallet, schema_version=7)
    assert legacy is not None and legacy.schema_version == 7


async def test_load_declared_reads_only_declared_namespaces(
    backend_sessionmaker: async_sessionmaker[AsyncSession] | None,
) -> None:
    service = Service(
        name="farm",
        title="Ферма",
        data={"farm.wallet": DataNamespace(Wallet, version=3), "other": Wallet},
    )
    async with IdentityHub(
        backend_sessionmaker,
        store=MemoryStore() if backend_sessionmaker is None else None,
        services=[service],
    ) as hub:
        space = await hub.spaces.ensure("data")
        identity = await space.identities.create(
            IdentityCreate(service=service, external_ref="wallet"), actor="тест"
        )
        await space.data.save(identity.id, "farm.wallet", Wallet(coins=30), expected_version=None)
        await space.data.save(identity.id, "legacy", OtherWallet(), expected_version=None)
        declared = await space.data.load_declared(identity.id)
        assert set(declared) == {"farm.wallet", "other"}
        assert declared["other"] is None
        record = declared["farm.wallet"]
        assert record is not None
        assert (record.schema_version, record.version, record.value) == (3, 1, Wallet(coins=30))


async def test_account_projection_includes_disabled_service_rows(
    backend_sessionmaker: async_sessionmaker[AsyncSession] | None,
) -> None:
    async with IdentityHub(
        backend_sessionmaker,
        store=MemoryStore() if backend_sessionmaker is None else None,
        service_templates=[Template()],
    ) as hub:
        space = await hub.spaces.ensure("data")
        definition = await hub.service_definitions.create(
            RuntimeServiceCreate(name="farm", title="Ферма", url=None, template="wallet/v1"),
            actor="тест",
        )
        identity = await space.identities.create(
            IdentityCreate(service="farm", external_ref="disabled-service"),
            actor="тест",
        )
        await hub.service_definitions.disable(
            "farm",
            expected_revision=definition.revision,
            actor="тест",
        )
        page = await space.admin.account_projection(SearchQuery(), columns=("external_ref", "access"))
        assert page.total == 1
        assert page.rows[0]["id"] == identity.id
        assert page.rows[0]["external_ref"] == "disabled-service"
        assert page.rows[0]["access"].credential_count == 0
