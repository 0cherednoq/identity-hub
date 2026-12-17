"""Типы потокового импорта и проверки."""

from collections.abc import AsyncGenerator, AsyncIterator
from typing import assert_type

from pydantic import BaseModel

from identity_hub import (
    AccountSource,
    ImportCheckReport,
    ImportProblem,
    ImportRecord,
    ImportReport,
    Service,
    SpaceHandle,
    Upload,
    run_source_sync,
)


async def check_and_run(space: SpaceHandle, records: AsyncIterator[ImportRecord | ImportProblem]) -> None:
    assert_type(await space.imports.check(service="example", records=records), ImportCheckReport)
    assert_type(await space.imports.run(service="example", records=records, actor="test"), ImportReport)


class Options(BaseModel):
    ref: str


class ExampleSource:
    title = "Пример"
    accepts = ()
    options = Options

    async def read(
        self, upload: Upload, options: BaseModel | None
    ) -> AsyncIterator[ImportRecord | ImportProblem]:
        assert isinstance(options, Options)
        value = await run_source_sync(str.upper, options.ref)
        assert_type(value, str)
        yield ImportRecord(value)


async def source_stream(space: SpaceHandle) -> None:
    source: AccountSource = ExampleSource()
    service = Service(name="example", title="Example", sources=(source,))
    records = space.imports.read_source(
        service=service, source="Пример", upload=Upload(), options=Options(ref="x")
    )
    assert_type(records, AsyncGenerator[ImportRecord | ImportProblem, None])
    assert_type(await space.imports.check(service=service, records=records), ImportCheckReport)
