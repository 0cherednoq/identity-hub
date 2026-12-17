"""Двоичные поля схем на обоих хранилищах."""

from dataclasses import replace
from datetime import UTC, datetime
from enum import Enum

import pytest
from pydantic import Base64Bytes, BaseModel, ConfigDict, SecretBytes, SecretStr, computed_field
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


class StrictDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunks: list[bytes]

    @computed_field
    @property
    def size(self) -> int:
        return sum(map(len, self.chunks))


class StrictSession(StrictDocument):
    token: SecretBytes


async def test_computed_fields_are_not_stored(space: SpaceHandle, service: Service) -> None:
    session = StrictSession(chunks=[_RAW, b""], token=SecretBytes(_RAW))
    strict = replace(service, name="strict_binary", session=StrictSession, data={"strict": StrictDocument})
    space.hub.register_service(strict)
    await space.hub.start()
    identity = await space.identities.create(
        IdentityCreate(
            service=strict, external_ref="strict", sessions={"default": session}, lifecycle="ready"
        ),
        actor="test",
    )
    assert session.size == 3
    async with space._tx(own=True) as tx:
        stored = await tx.get_session(identity.id, "default")
    assert stored is not None
    assert stored[0] == {
        "chunks": [{"$identity_hub.base64": _ENCODED}, {"$identity_hub.base64": ""}],
        "token": {"$identity_hub.base64": _ENCODED},
    }
    async with space.pools.define("strict", service=strict, holder="worker").lease() as lease:
        assert await lease.session() == session
    document = StrictDocument(chunks=[_RAW])
    await space.data.save(identity.id, "strict", document, expected_version=None)
    loaded = await space.data.load(identity.id, "strict", StrictDocument)
    assert loaded is not None and loaded.value == document

    run_id = await space.imports.stage(
        service=strict,
        records=[ImportRecord("strict-import", sessions={"default": session})],
        source="binary",
        actor="test",
    )
    assert await space.hub._import_runner.run_once() == 1
    run = await space.imports.get(run_id)
    assert (run.created, run.failed, run.state) == (1, 0, "succeeded")


class TextCredentials(BaseModel):
    login: str
    password: SecretStr


class TextSession(BaseModel):
    token: SecretStr
    issued: datetime


class ProfileKind(Enum):
    PRIMARY = "primary"


class NestedProfile(BaseModel):
    kind: ProfileKind
    since: datetime
    private: SecretStr


class TextProfile(BaseModel):
    nested: NestedProfile
    note: str | None = None


async def test_nonbinary_json_and_fingerprints_match_next(space: SpaceHandle) -> None:
    issued = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    credentials = TextCredentials(login="agent", password=SecretStr("password"))
    session = TextSession(token=SecretStr("session"), issued=issued)
    profile = TextProfile(
        nested=NestedProfile(kind=ProfileKind.PRIMARY, since=issued, private=SecretStr("private"))
    )
    text = Service(
        name="text_fields",
        title="Текстовые поля",
        credentials=TextCredentials,
        session=TextSession,
        profile=TextProfile,
    )
    space.hub.register_service(text)
    await space.hub.start()
    identity = await space.identities.create(
        IdentityCreate(
            service=text,
            external_ref="text",
            credentials=credentials,
            sessions={"default": session},
            profile=profile,
        ),
        actor="test",
    )
    async with space._tx(own=True) as tx:
        stored_credentials = await tx.get_credential(identity.id, "default", "default")
        stored_session = await tx.get_session(identity.id, "default")
        session_history = await tx.session_history(identity.id, "default")
        stored_identity = await tx.get_identity(identity.id)

    # Эталоны получены из сериализации и value_fingerprint на next (240077f).
    assert stored_credentials is not None and stored_credentials[0] == {
        "login": "agent",
        "password": "password",
    }
    assert stored_session is not None and stored_session[0] == {
        "token": "session",
        "issued": "2026-01-02T03:04:05Z",
    }
    assert stored_identity is not None
    assert stored_identity.profile == {
        "nested": {"kind": "primary", "since": "2026-01-02T03:04:05Z", "private": "**********"}
    }
    assert (
        stored_credentials[1].value_fingerprint
        == "c3fcbd27b085ed8ce374c63dbd8fc1a39b5d9f87a0ad51999497e6219be92ba4"
    )
    assert (
        session_history[-1].value_fingerprint
        == "5a24e92acd20b56cd04b012ca926822af2fffefac615e2d188b1a44b53b42970"
    )
    assert value_fingerprint(profile) == "9b435c6aaf40e67f129ffd17be1989c021260b7c1a34197b7ee2b3645c40d1c5"
    assert (
        value_fingerprint(stored_identity.profile)
        == "7ec0e1edf7662c1f37f6ea3f9ebf4bde4f1ef3a8390740a401a4a19dea027405"
    )


async def test_import_update_keeps_stored_binary_profile_fields(
    space: SpaceHandle, service: Service, value: dict[str, str | bytes]
) -> None:
    created = await space.imports.run(
        service=service,
        records=[ImportRecord("partial-binary", profile={**value, "title": "старое"})],
        actor="test",
    )
    (identity_id,) = created.created

    report = await space.imports.run(
        service=service,
        records=[ImportRecord("partial-binary", profile={"title": "новое"})],
        on_existing="update",
        actor="test",
    )

    assert (report.updated, report.failed) == ([identity_id], [])
    identity = await space.identities.get(identity_id)
    assert identity.profile == {"raw": _RAW, "encoded": _RAW, "title": "новое"}
