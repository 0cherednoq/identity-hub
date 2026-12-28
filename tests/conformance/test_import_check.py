from __future__ import annotations

from uuid import uuid4

import pytest

from identity_hub import IdentityHub, ImportFieldError, ImportProblem, ImportRecord, NotFound, SpaceHandle

pytestmark = pytest.mark.conformance


@pytest.mark.parametrize("mode", ["skip", "fail"])
async def test_check_and_run_share_errors_and_matches(
    hub_under_test: IdentityHub, space: SpaceHandle, mode: str
) -> None:
    service = "fake_tg"
    other = hub_under_test.space(f"s-{uuid4().hex[:8]}", create=True)
    local = await space.imports.run(service=service, records=[ImportRecord("local")], actor="test")
    await other.imports.run(service=service, records=[ImportRecord("other")], actor="test")
    problem = ImportProblem("строка 5", "файл оборван")
    records = [
        ImportRecord("fresh"),
        ImportRecord(" local "),
        ImportRecord(" fresh "),
        ImportRecord("other"),
        problem,
        ImportRecord("invalid", sessions={"default": {}}),
        ImportRecord("broken", links={"recovery": "missing"}),
        ImportRecord("by-id", id=local.created[0]),
        ImportRecord("linked", links={"recovery": "fresh"}),
    ]

    check = await space.imports.check(service=service, records=iter(records), on_existing=mode)

    assert check.problems == [problem]
    assert [item.match for item in check.records] == [
        "new",
        "existing",
        "duplicate",
        "other_space",
        None,
        "new",
        "existing",
        "new",
    ]
    assert check.records[1].identity_id == check.records[-2].identity_id == local.created[0]
    assert [error.path for error in check.records[4].errors] == ["sessions.default.auth_key"]
    assert check.records[5].errors == (ImportFieldError("links.recovery", "связанный аккаунт не найден"),)
    assert await space.identities.find(service=service, external_ref="fresh") is None
    assert (await space.identities.get(local.created[0])).revision == local.created_revisions[
        local.created[0]
    ]

    run = await space.imports.run(service=service, records=records, on_existing=mode, actor="test")
    assert len(run.created) == sum(row.match == "new" and not row.errors for row in check.records)
    assert dict(run.failed) == {
        problem.source: problem.message,
        **{row.external_ref: row.reason for row in check.records if row.errors},
    }
    assert [ref for ref, _ in run.skipped] == (
        [" fresh "] if mode == "fail" else [" fresh ", " local ", "by-id"]
    )


async def test_check_of_new_space_does_not_create_it(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    other = hub_under_test.space(f"s-{uuid4().hex[:8]}", create=True)
    await space.imports.run(service="fake_tg", records=[ImportRecord("occupied")], actor="test")

    report = await other.imports.check(
        service="fake_tg", records=[ImportRecord("free"), ImportRecord("occupied")]
    )

    assert [item.match for item in report.records] == ["new", "other_space"]
    with pytest.raises(NotFound):
        await hub_under_test.spaces.get(other.slug)
