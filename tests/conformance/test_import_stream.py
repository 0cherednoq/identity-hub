from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import pytest

from identity_hub import ImportProblem, ImportRecord, SpaceHandle

pytestmark = pytest.mark.conformance


@pytest.mark.parametrize("kind", ["list", "sync", "async"])
async def test_run_accepts_read_problems_in_stream(space: SpaceHandle, kind: str) -> None:
    items = [ImportRecord("+1"), ImportProblem("вторая строка", "ошибка чтения"), ImportRecord("+3")]

    async def async_items() -> AsyncIterator[ImportRecord | ImportProblem]:
        for item in items:
            if item is items[-1]:
                await space.identities.get_by_ref("fake_tg", "+1")
            yield item

    def sync_items() -> Iterator[ImportRecord | ImportProblem]:
        yield from items

    records = {"list": items, "sync": sync_items(), "async": async_items()}[kind]
    report = await space.imports.run(service="fake_tg", records=records, actor="test", batch_size=1)

    assert len(report.created) == 2
    assert report.failed == [("вторая строка", "ошибка чтения")]
