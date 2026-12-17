"""Типы потокового импорта и проверки."""

from collections.abc import AsyncIterator
from typing import assert_type

from identity_hub import ImportCheckReport, ImportProblem, ImportRecord, ImportReport, SpaceHandle


async def check_and_run(space: SpaceHandle, records: AsyncIterator[ImportRecord | ImportProblem]) -> None:
    assert_type(await space.imports.check(service="example", records=records), ImportCheckReport)
    assert_type(await space.imports.run(service="example", records=records, actor="test"), ImportReport)
