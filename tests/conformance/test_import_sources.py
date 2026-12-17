from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from threading import get_ident
from zipfile import ZipFile

import pytest
from pydantic import BaseModel

from identity_hub import (
    AccountSource,
    IdentityHub,
    ImportProblem,
    ImportRecord,
    Service,
    SpaceHandle,
    Upload,
    ValidationFailed,
    run_source_sync,
)

pytestmark = pytest.mark.conformance


async def _register_example(hub: IdentityHub, source: AccountSource) -> None:
    hub.register_service(Service(name="example", title="Example", sources=(source,)))
    await hub.start()


class Archive:
    title = "Архив"
    accepts = (".zip",)
    options = None

    async def read(
        self, upload: Upload, options: BaseModel | None
    ) -> AsyncIterator[ImportRecord | ImportProblem]:
        for path in upload.files:
            with ZipFile(path) as archive:
                for name in archive.namelist():
                    try:
                        ref = await run_source_sync(self._read_ref, archive, name)
                    except json.JSONDecodeError:
                        yield ImportProblem(name, "некорректный JSON")
                    else:
                        yield ImportRecord(ref)

    @staticmethod
    def _read_ref(archive: ZipFile, name: str) -> str:
        return str(json.loads(archive.read(name))["ref"])


async def test_archive_with_one_bad_member(
    hub_under_test: IdentityHub, space: SpaceHandle, tmp_path: Path
) -> None:
    await _register_example(hub_under_test, Archive())
    path = tmp_path / "accounts.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr("first.json", json.dumps({"ref": "first"}))
        archive.writestr("broken.json", "{")
        archive.writestr("last.json", json.dumps({"ref": "last"}))
    upload = Upload((path,))

    check = await space.imports.check(
        service="example", records=space.imports.read_source(service="example", source=0, upload=upload)
    )
    run = await space.imports.run(
        service="example",
        records=space.imports.read_source(service="example", source="Архив", upload=upload),
        actor="test",
    )
    assert [row.external_ref for row in check.records] == ["first", "last"]
    assert check.problems == [ImportProblem("broken.json", "некорректный JSON")]
    assert len(run.created) == 2
    assert run.failed == [("broken.json", "некорректный JSON")]


class Interrupted:
    title = "Список"
    accepts = ()
    options = None

    async def read(self, upload: Upload, options: BaseModel | None) -> AsyncIterator[ImportRecord]:
        yield ImportRecord("first")
        raise RuntimeError("текст с секретом")


async def test_raised_exception_keeps_previous_records(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    await _register_example(hub_under_test, Interrupted())

    run = await space.imports.run(
        service="example", records=space.imports.read_source(service="example", source=0), actor="test"
    )

    assert len(run.created) == 1
    assert run.failed == [("Список: first", "RuntimeError")]


class Options(BaseModel):
    ref: str


class FromOptions:
    title = "Параметры"
    accepts = ()
    options = Options

    def __init__(self) -> None:
        self.reads = 0

    async def read(self, upload: Upload, options: BaseModel | None) -> AsyncIterator[ImportRecord]:
        self.reads += 1
        assert not upload.files
        assert isinstance(options, Options)
        assert await run_source_sync(get_ident) != get_ident()
        yield ImportRecord(options.ref)


async def test_no_files_and_validates_options_before_reading(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    source = FromOptions()
    await _register_example(hub_under_test, source)

    with pytest.raises(ValidationFailed, match=r"options\.ref"):
        async for _ in space.imports.read_source(service="example", source=0, options={"ref": 12}):
            pytest.fail("чтение началось до проверки параметров")
    assert source.reads == 0

    run = await space.imports.run(
        service="example",
        records=space.imports.read_source(service="example", source=0, options={"ref": "example-1"}),
        actor="test",
    )
    assert source.reads == 1
    assert len(run.created) == 1
    assert not run.failed


class Waiting:
    title = "Ожидание"
    accepts = ()
    options = None

    def __init__(self) -> None:
        self.waiting = asyncio.Event()
        self.closed = asyncio.Event()

    async def read(self, upload: Upload, options: BaseModel | None) -> AsyncIterator[ImportRecord]:
        try:
            yield ImportRecord("first")
            self.waiting.set()
            await asyncio.Event().wait()
        finally:
            self.closed.set()


async def test_timeout_keeps_previous_records(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    source = Waiting()
    await _register_example(hub_under_test, source)

    run = await space.imports.run(
        service="example",
        records=space.imports.read_source(service="example", source=0, timeout=0.05),
        actor="test",
    )

    assert len(run.created) == 1
    assert run.failed == [("Ожидание: first", "превышен предел времени чтения")]
    assert source.closed.is_set()


async def test_cancelling_source_propagates_and_closes_it(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    source = Waiting()
    await _register_example(hub_under_test, source)

    async def drain() -> None:
        async for _ in space.imports.read_source(service="example", source=0, timeout=None):
            pass

    task = asyncio.create_task(drain())
    await asyncio.wait_for(source.waiting.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert source.closed.is_set()


async def test_cancelling_consumer_during_write_closes_source(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    source = Waiting()
    await _register_example(hub_under_test, source)
    writing = asyncio.Event()

    async def on_batch(session: object, created: object) -> None:
        writing.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        space.imports.run(
            service="example",
            records=space.imports.read_source(service="example", source=0),
            actor="test",
            batch_size=1,
            on_batch=on_batch,
        )
    )
    await asyncio.wait_for(writing.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert source.closed.is_set()
    assert await space.identities.find(service="example", external_ref="first") is None


async def test_deadline_does_not_cancel_code_between_reads(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    source = Waiting()
    await _register_example(hub_under_test, source)

    async with aclosing(space.imports.read_source(service="example", source=0, timeout=0.05)) as stream:
        assert await anext(stream) == ImportRecord("first")
        await asyncio.sleep(0.1)
        assert await anext(stream) == ImportProblem("Ожидание: first", "превышен предел времени чтения")
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    assert source.closed.is_set()


class TextFileImporter:
    def can_import(self, path: Path) -> bool:
        return path.suffix == ".txt"

    def read(self, path: Path) -> Iterator[ImportRecord]:
        thread_id = get_ident()
        yield ImportRecord(path.read_text(encoding="utf-8"))
        assert get_ident() == thread_id
        yield ImportRecord("second")


async def test_legacy_importers_are_available_as_files_source(
    hub_under_test: IdentityHub, space: SpaceHandle, tmp_path: Path
) -> None:
    service = Service(name="example", title="Example", importers=(TextFileImporter(),))
    service = replace(service, title="Example files")
    assert [source.title for source in service.sources] == ["Файлы"]
    hub_under_test.register_service(service)
    await hub_under_test.start()
    path = tmp_path / "account.txt"
    path.write_text("example-1", encoding="utf-8")
    unknown = tmp_path / "unknown.dat"
    unknown.touch()

    run = await space.imports.run(
        service=service,
        records=space.imports.read_source(service=service, source="Файлы", upload=Upload((path, unknown))),
        actor="test",
    )

    assert len(run.created) == 2
    assert run.failed == [("unknown.dat", "нет импортёра для файла")]
