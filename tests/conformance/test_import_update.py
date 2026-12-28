"""Частичное обновление аккаунтов через импорт."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import BaseModel
from tests.fixtures.services import FAKE_TG

from identity_hub import IdentityHub, ImportRecord, OnExisting, SecretRef, Service, SpaceHandle, Upload
from identity_hub.importing import ImportRunner

pytestmark = pytest.mark.conformance


async def test_update_merges_passed_fields_and_refreshes_search(space: SpaceHandle) -> None:
    original = ImportRecord(
        "partial",
        profile={"first_name": "Oldsearch", "country": "UA"},
        attributes={"device": "tablet", "app_version": "32"},
        labels={"priority": 10, "stable": "yes"},
        tags=frozenset({"first"}),
        note="сохранить",
    )
    created = await space.imports.run(service=FAKE_TG, records=[original], actor="test")
    (identity_id,) = created.created
    patch = ImportRecord(
        "partial",
        profile={"first_name": "Newsearch", "country": ""},
        attributes={"device": "laptop", "app_version": []},
        labels={"priority": 0, "stable": ""},
        tags=frozenset({"second"}),
        note="",
    )
    check = await space.imports.check(service=FAKE_TG, records=[patch], on_existing="update")
    (preview,) = check.records
    assert (preview.match, preview.identity_id, preview.errors) == ("existing", identity_id, ())
    assert preview.changed_fields == ("attributes", "labels", "profile", "tags")
    before = await space.identities.get(identity_id)
    assert before.profile == original.profile

    report = await space.imports.run(
        service=FAKE_TG, records=[patch], on_existing=OnExisting.UPDATE, actor="test"
    )
    assert report.updated == [identity_id]
    after = await space.identities.get(identity_id)
    assert after.profile == {"first_name": "Newsearch", "country": "UA"}
    assert after.attributes == {"device": "laptop", "app_version": "32"}
    assert after.labels == {"priority": 0, "stable": "yes"}
    assert set(after.tags) == {"first", "second"}
    assert after.note == "сохранить"
    assert after.revision > before.revision
    assert report.updated_revisions == {identity_id: after.revision}
    assert [row.id for row in (await space.identities.search("Newsearch")).items] == [identity_id]
    assert not (await space.identities.search("Oldsearch")).items
    (event,) = [
        entry
        for entry in (await space.admin.event_page()).items
        if entry.type == "identity.updated" and entry.identity_id == identity_id
    ]
    assert event.data["fields"] == list(preview.changed_fields)


async def test_clear_and_repeat(space: SpaceHandle) -> None:
    original = ImportRecord(
        "clearable",
        profile={"first_name": "Ада", "last_name": "Лавлейс"},
        attributes={"device": "tablet"},
        labels={"remove": True, "keep": True},
        tags=frozenset({"remove", "keep"}),
        note="старая",
    )
    (identity_id,) = (await space.imports.run(service=FAKE_TG, records=[original], actor="test")).created
    patch = ImportRecord(
        "clearable",
        profile={"first_name": None, "last_name": "перезаписать"},
        attributes={"app_version": {}},
        credentials={},
        sessions={"default": {}},
        clear=frozenset({"note", "profile.last_name", "attributes.device", "labels.remove", "tags.remove"}),
    )
    report = await space.imports.run(service=FAKE_TG, records=[patch], on_existing="update", actor="test")
    assert report.updated == [identity_id]
    current = await space.identities.get(identity_id)
    assert current.note is None
    assert current.profile == {"first_name": "Ада"}
    assert current.attributes == {"app_version": "10.0"}
    assert current.labels == {"keep": True}
    assert set(current.tags) == {"keep"}

    check = await space.imports.check(service=FAKE_TG, records=[patch], on_existing="update")
    (preview,) = check.records
    assert preview.changed_fields == ()
    repeat = await space.imports.run(service=FAKE_TG, records=[patch], on_existing="update", actor="test")
    assert repeat.updated == []
    assert repeat.skipped == [("clearable", preview.reason)] and preview.reason
    assert (await space.identities.get(identity_id)).revision == current.revision


async def test_update_keeps_old_password_and_replaces_session_in_place(space: SpaceHandle) -> None:
    original = ImportRecord(
        "access",
        credentials={"phone": "access", "password": "old"},
        sessions={"default": {"auth_key": "old"}},
    )
    (identity_id,) = (await space.imports.run(service=FAKE_TG, records=[original], actor="test")).created
    patch = replace(
        original,
        credentials={"phone": "access", "password": "new"},
        sessions={"default": {"auth_key": "new"}},
        links={"recovery": "missing"},
        proxy="неиспользуемый адрес",
    )
    check = await space.imports.check(service=FAKE_TG, records=[patch], on_existing="update")
    assert check.records[0].changed_fields == ("credentials", "sessions")
    assert not check.records[0].errors
    before = await space.identities.get(identity_id)
    before_card = await space.secrets.describe(identity_id)
    report = await space.imports.run(service=FAKE_TG, records=[patch], on_existing="update", actor="test")
    assert report.updated == [identity_id]
    card = await space.secrets.describe(identity_id)
    passwords = [
        (await space.secrets.reveal(identity_id, SecretRef.credential(row.kind, row.name)))["password"]
        for row in card.credential_records
    ]
    assert sorted(passwords) == ["new", "old"]
    assert card.sessions[0].version == before_card.sessions[0].version + 1
    assert (await space.secrets.reveal(identity_id, SecretRef.session()))["auth_key"] == "new"
    after = await space.identities.get(identity_id)
    assert after.revision > before.revision
    repeat = await space.imports.run(service=FAKE_TG, records=[patch], on_existing="update", actor="test")
    assert repeat.updated == [] and len(repeat.skipped) == 1
    assert (await space.identities.get(identity_id)).revision == after.revision


class _RequiredProfile(BaseModel):
    required: str
    optional: str | None = None


async def test_update_validates_merged_value_per_record(
    space: SpaceHandle, hub_under_test: IdentityHub
) -> None:
    service = Service(name="update_profile", title="Update Profile", profile=_RequiredProfile)
    hub_under_test.register_service(service)
    await hub_under_test.start()
    seeds = [ImportRecord(ref, profile={"required": "есть"}) for ref in ("valid", "invalid")]
    created = await space.imports.run(service=service, records=seeds, actor="test")
    records = [
        ImportRecord("invalid", clear=frozenset({"profile.required"})),
        ImportRecord("valid", profile={"optional": "новое"}),
    ]
    check = await space.imports.check(service=service, records=records, on_existing="update")
    invalid, valid = check.records
    assert [error.path for error in invalid.errors] == ["profile.required"]
    assert valid.changed_fields == ("profile",)
    report = await space.imports.run(service=service, records=records, on_existing="update", actor="test")
    assert report.failed == [("invalid", invalid.reason)]
    assert report.updated == [valid.identity_id] == created.created[:1]
    assert (await space.identities.get(created.created[1])).profile == {"required": "есть"}


@pytest.mark.parametrize("mode", list(OnExisting))
async def test_clear_rejected_per_record(space: SpaceHandle, mode: OnExisting) -> None:
    invalid = ImportRecord("bad-clear", clear=frozenset({"profile."}))
    records = [invalid, ImportRecord("good-clear")]
    check = await space.imports.check(service=FAKE_TG, records=records, on_existing=mode)
    rejected = check.records[0]
    assert rejected.errors and rejected.reason and "clear" in rejected.reason
    if mode is not OnExisting.UPDATE:
        assert "on_existing=update" in rejected.reason
    report = await space.imports.run(service=FAKE_TG, records=records, on_existing=mode, actor="test")
    assert report.failed == [(invalid.external_ref, rejected.reason)]
    assert len(report.created) == 1


async def test_stage_update_restores_clear_and_handles_explicit_id(
    space: SpaceHandle, hub_under_test: IdentityHub
) -> None:
    original = ImportRecord("staged-update", note="очистить")
    (identity_id,) = (await space.imports.run(service=FAKE_TG, records=[original], actor="test")).created
    run_id = await space.imports.stage(
        service=FAKE_TG,
        records=[
            ImportRecord(original.external_ref, id=identity_id, clear=frozenset({"note"})),
            ImportRecord("bad-stage", clear=frozenset({"credentials"})),
            ImportRecord("new-stage"),
        ],
        source="staged.csv",
        on_existing="update",
        actor="test",
    )
    assert await ImportRunner(hub_under_test).run_once() == 3
    run = await space.imports.get(run_id)
    assert (run.on_existing, run.created, run.updated, run.skipped, run.failed) == ("update", 1, 1, 0, 1)
    assert (await space.identities.get(identity_id)).note is None


class _Files:
    def can_import(self, path: Path) -> bool:
        return path.suffix == ".txt"

    def read(self, path: Path) -> Iterator[ImportRecord]:
        yield ImportRecord(path.stem, note=path.read_text(encoding="utf-8"))


async def test_update_from_files_and_source(
    space: SpaceHandle, hub_under_test: IdentityHub, tmp_path: Path
) -> None:
    service = replace(FAKE_TG, name="update_files", importers=(_Files(),))
    hub_under_test.register_service(service)
    await hub_under_test.start()
    (identity_id,) = (
        await space.imports.run(service=service, records=[ImportRecord("import")], actor="test")
    ).created
    path = tmp_path / "import.txt"
    path.write_text("из файла", encoding="utf-8")
    report = await space.imports.run_files(service=service, paths=[path], on_existing="update", actor="test")
    assert report.updated == [identity_id]

    path.write_text("из источника", encoding="utf-8")
    upload = Upload(files=(path,))
    source = space.imports.read_source(service=service, source=0, upload=upload)
    check = await space.imports.check(service=service, records=source, on_existing="update")
    assert check.records[0].changed_fields == ("note",)
    source = space.imports.read_source(service=service, source=0, upload=upload)
    report = await space.imports.run(service=service, records=source, on_existing="update", actor="test")
    assert report.updated == [identity_id]
    assert (await space.identities.get(identity_id)).note == "из источника"
