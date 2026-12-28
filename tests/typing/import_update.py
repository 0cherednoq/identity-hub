"""Типы частичного обновления при импорте."""

from typing import assert_type

from identity_hub import ImportCheckReport, ImportRecord, ImportReport, OnExisting, SpaceHandle


async def update(space: SpaceHandle) -> None:
    record = ImportRecord("example", clear=frozenset({"note"}))
    assert_type(record.clear, frozenset[str])
    check = await space.imports.check(service="example", records=[record], on_existing=OnExisting.UPDATE)
    assert_type(check, ImportCheckReport)
    assert_type(check.records[0].changed_fields, tuple[str, ...])
    report = await space.imports.run(
        service="example", records=[record], on_existing=OnExisting.UPDATE, actor="test"
    )
    assert_type(report, ImportReport)
