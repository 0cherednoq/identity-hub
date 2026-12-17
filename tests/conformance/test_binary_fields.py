"""Двоичные поля схем на обоих хранилищах."""

from dataclasses import replace

import pytest
from pydantic import Base64Bytes, BaseModel
from tests.fixtures.services import FAKE_TG

from identity_hub import IdentityCreate, IdentityHub, ImportRecord, Service, SpaceHandle, ValidationFailed
from identity_hub.domain.fingerprint import sha256, value_fingerprint

pytestmark = pytest.mark.conformance

_RAW = b"\x00\xff\xfe"
_ENCODED = "AP/+"


class BinaryFields(BaseModel):
    raw: bytes = b""
    encoded: Base64Bytes = b""
    title: str = "бирюзовый"


class BinaryDocument(BaseModel):
    nested: list[BinaryFields]


@pytest.fixture
async def service(hub_under_test: IdentityHub) -> Service:
    service = replace(
        FAKE_TG,
        name="binary_fields",
        credentials=BinaryFields,
        session=BinaryFields,
        session_slots={"web": BinaryFields},
        profile=BinaryFields,
        attributes=BinaryFields,
        data={"binary": BinaryDocument},
        filterable_profile=frozenset({"title", "raw"}),
        searchable_profile=frozenset({"title", "raw"}),
    )
    hub_under_test.register_service(service)
    await hub_under_test.start()
    return service


@pytest.fixture
def value() -> dict[str, str | bytes]:
    return {"raw": _RAW, "encoded": _ENCODED}


async def test_binary_credentials_and_sessions(
    space: SpaceHandle, service: Service, value: dict[str, str | bytes]
) -> None:
    identity = await space.identities.create(
        IdentityCreate(
            service=service,
            external_ref="secrets",
            credentials=value,
            sessions={"default": value},
            lifecycle="ready",
        ),
        actor="test",
    )
    async with space._tx(own=True) as tx:
        stored = await tx.get_credentials(identity.id)
        assert stored is not None
        assert stored["raw"] == stored["encoded"] == {"$identity_hub.base64": _ENCODED}
    async with space.pools.define("binary", service=service, holder="worker").lease() as lease:
        credentials = await lease.credentials()
        session = await lease.session()
        assert isinstance(credentials, BinaryFields) and credentials.raw == credentials.encoded == _RAW
        assert isinstance(session, BinaryFields) and session.raw == session.encoded == _RAW
        await lease.save_session(BinaryFields(raw=b"\xff", encoded=_ENCODED))

    replacement = {"raw": b"\xff", "encoded": _ENCODED}
    await space.secrets.replace_credentials(identity.id, replacement, actor="test", idempotency_key="cred")
    await space.secrets.replace_session(identity.id, replacement, slot="web", actor="test")
    for ref in ("credentials", "session", "session:web"):
        secret = await space.secrets.reveal(identity.id, ref, actor="test", reason="проверка")
        assert secret["raw"] == b"\xff"
        assert secret["encoded"] == _RAW


async def test_binary_profile_and_attributes(
    space: SpaceHandle, service: Service, value: dict[str, str | bytes]
) -> None:
    identity = await space.identities.create(
        IdentityCreate(service=service, external_ref="open", profile=value, attributes=value), actor="test"
    )
    identity = await space.identities.get(identity.id)
    for fields in (identity.profile, identity.attributes):
        assert fields["raw"] == fields["encoded"] == _RAW
    card = await space.identities.card(identity.id)
    assert card.identity.profile == identity.profile
    assert card.identity.attributes == identity.attributes

    updated = await space.identities.update(identity.id, profile={"title": "янтарный"}, actor="test")
    assert updated.profile == {"raw": _RAW, "encoded": _RAW, "title": "янтарный"}
    updated = await space.identities.replace_profile(identity.id, BinaryFields(**value), actor="test")
    assert updated.profile["encoded"] == _RAW
    updated = await space.identities.replace_attributes(identity.id, BinaryFields(**value), actor="test")
    assert updated.attributes["encoded"] == _RAW

    catalog = await space.fields.catalog(service.name)
    for key in ("profile.raw", "profile.encoded", "attributes.raw", "attributes.encoded"):
        assert catalog[key].kind == "binary"
        assert not catalog[key].filterable and not catalog[key].sortable
    page = await space.identities.search("бирюзовый")
    assert [item.id for item in page.items] == [identity.id]
    page = await space.identities.search("title:бирюзовый")
    assert [item.id for item in page.items] == [identity.id]
    with pytest.raises(ValidationFailed):
        await space.identities.search("raw:AP/+")


async def test_binary_data(space: SpaceHandle, service: Service, value: dict[str, str | bytes]) -> None:
    identity = await space.identities.create(
        IdentityCreate(service=service, external_ref="data"), actor="test"
    )
    doc = BinaryDocument(nested=[BinaryFields(**value)])
    await space.data.save(identity.id, "binary", doc, expected_version=None)
    stored = await space.data.load(identity.id, "binary", BinaryDocument)
    assert stored is not None and stored.value == doc
    assert stored.value.nested[0].raw == stored.value.nested[0].encoded == _RAW


@pytest.mark.parametrize("staged", [False, True], ids=["run", "stage"])
async def test_binary_import(
    space: SpaceHandle, service: Service, value: dict[str, str | bytes], staged: bool
) -> None:
    records = [
        ImportRecord(
            "imported", credentials=value, profile=value, sessions={"default": BinaryFields(**value)}
        )
    ]
    if staged:
        run_id = await space.imports.stage(service=service, records=records, source="binary", actor="test")
        assert await space.hub._import_runner.run_once() == 1
        run = await space.imports.get(run_id)
        assert (run.created, run.failed, run.state) == (1, 0, "succeeded")
    else:
        report = await space.imports.run(service=service, records=records, actor="test")
        assert not report.failed and len(report.created) == 1

    identity = await space.identities.get_by_ref(service, "imported")
    assert identity.profile["raw"] == identity.profile["encoded"] == _RAW
    for ref in ("credentials", "session"):
        secret = await space.secrets.reveal(identity.id, ref, actor="test", reason="проверка")
        assert secret["raw"] == secret["encoded"] == _RAW


async def test_binary_json_size_limit(space: SpaceHandle, service: Service) -> None:
    with pytest.raises(ValidationFailed, match="512 KiB"):
        await space.identities.create(
            IdentityCreate(
                service=service,
                external_ref="large",
                sessions={"default": {"raw": b"\xff" * (400 * 1024), "encoded": _ENCODED}},
            ),
            actor="test",
        )


def test_binary_fingerprint() -> None:
    assert value_fingerprint({"key": _RAW}) == value_fingerprint({"key": bytes(bytearray(_RAW))})
    assert value_fingerprint({"key": _RAW}) != value_fingerprint({"key": b"\x00\xff"})
    assert value_fingerprint({"key": _RAW}) != value_fingerprint({"key": _ENCODED})
    assert value_fingerprint({"key": _ENCODED}) == sha256('{"key":"AP/+"}')
