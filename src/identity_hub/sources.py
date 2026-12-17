"""Источники аккаунтов и запуск пользовательского чтения."""

from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel

from identity_hub.errors import ValidationFailed, describe_error

if TYPE_CHECKING:
    from identity_hub.hub import IdentityHub
    from identity_hub.importing import ImportProblem, ImportRecord
    from identity_hub.protocols import FileImporter
    from identity_hub.service import Service

__all__ = ["AccountSource", "Upload", "run_source_sync"]


@dataclass(frozen=True, slots=True)
class Upload:
    """Пути к файлам с исходными именами. Файлы могут отсутствовать."""

    files: tuple[Path, ...] = ()


class AccountSource(Protocol):
    """Декларация и асинхронное чтение аккаунтов в формате приложения."""

    @property
    def title(self) -> str: ...
    @property
    def accepts(self) -> tuple[str, ...]: ...
    @property
    def options(self) -> type[BaseModel] | None: ...

    def read(
        self, upload: Upload, options: BaseModel | None
    ) -> AsyncIterator[ImportRecord | ImportProblem]: ...


async def run_source_sync[**P, T](reader: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """Выполнить один блокирующий шаг чтения в рабочем потоке."""

    return await asyncio.to_thread(reader, *args, **kwargs)


@dataclass(frozen=True, slots=True)
class _FilesSource:
    importers: tuple[FileImporter, ...]

    title = "Файлы"
    accepts: tuple[str, ...] = ()
    options = None

    async def read(
        self, upload: Upload, options: BaseModel | None
    ) -> AsyncIterator[ImportRecord | ImportProblem]:
        from identity_hub.importing import ImportProblem

        loop = asyncio.get_running_loop()
        # У синхронного импортёра один поток на всё чтение, включая итерацию.
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            for path in upload.files:
                try:
                    importer = await loop.run_in_executor(executor, _file_importer, self.importers, path)
                    if importer is None:
                        yield ImportProblem(path.name, "нет импортёра для файла")
                        continue
                    async with aclosing(_iter_file_records(importer, path, executor=executor)) as records:
                        async for record in records:
                            yield record
                except Exception as exc:
                    yield ImportProblem(path.name, describe_error(exc))
        finally:
            executor.shutdown(wait=False, cancel_futures=True)


def _file_importer(importers: tuple[FileImporter, ...], path: Path) -> FileImporter | None:
    return next((importer for importer in importers if importer.can_import(path)), None)


async def _iter_file_records(
    importer: FileImporter, path: Path, *, executor: ThreadPoolExecutor | None = None
) -> AsyncGenerator[ImportRecord, None]:
    """Поддержать async-генератор, Iterable и корутину с Iterable (R2-F27)."""
    loop = asyncio.get_running_loop()
    result = (
        importer.read(path) if executor is None else await loop.run_in_executor(executor, importer.read, path)
    )
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, AsyncIterable):
        stream = aiter(result)
        try:
            async for record in stream:
                yield record
        finally:
            if executor is not None:
                await _close_source(stream)
    elif executor is not None:
        records = await loop.run_in_executor(executor, iter, result)
        while True:
            item: ImportRecord | None = await loop.run_in_executor(executor, lambda: next(records, None))
            if item is None:
                break
            yield item
    else:
        for record in result:
            yield record


def _select_source(sources: tuple[AccountSource, ...], source: int | str) -> AccountSource:
    if type(source) is int and 0 <= source < len(sources):
        return sources[source]
    if isinstance(source, str):
        matches = [item for item in sources if item.title == source]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise ValidationFailed("source: имя неоднозначно, укажите индекс")
    raise ValidationFailed("source: источник не найден")


def _source_options(source: AccountSource, options: Mapping[str, Any] | BaseModel | None) -> BaseModel | None:
    from identity_hub.domain.data import validate_model

    schema = source.options
    if schema is None:
        if isinstance(options, BaseModel) or options:
            raise ValidationFailed("options: источник не принимает параметры")
        return None
    try:
        data = options.model_dump() if isinstance(options, BaseModel) else options
        return validate_model(schema, {} if data is None else data, "options")
    except ValidationFailed:
        raise
    except Exception as exc:
        raise ValidationFailed(f"options: {describe_error(exc)}") from None


async def _close_source(iterator: AsyncIterator[Any]) -> None:
    close = getattr(iterator, "aclose", None)
    if close is not None:
        await close()


async def _read_source(
    hub: IdentityHub,
    *,
    service: Service | str,
    source: int | str,
    upload: Upload,
    options: Mapping[str, Any] | BaseModel | None,
    read_timeout: float | None,
) -> AsyncGenerator[ImportRecord | ImportProblem, None]:
    from identity_hub.importing import ImportProblem, ImportRecord

    svc = await hub.resolve_service(service)
    reader = _select_source(svc.sources, source)
    if read_timeout is not None and (not math.isfinite(read_timeout) or read_timeout <= 0):
        raise ValidationFailed("timeout: нужно положительное число секунд или None")
    validated = _source_options(reader, options)
    loop = asyncio.get_running_loop()
    deadline = None if read_timeout is None else loop.time() + read_timeout
    iterator = None
    place = reader.title
    failure = None
    timed_out = "превышен предел времени чтения"
    try:
        iterator = aiter(reader.read(upload, validated))
        while True:
            if deadline is not None and loop.time() >= deadline:
                failure = timed_out
                break
            # Предел действует на чтение, таймер не может отменить вызывающий код в момент yield.
            scope = asyncio.timeout_at(deadline)
            try:
                async with scope:
                    item = await anext(iterator)
            except StopAsyncIteration:
                break
            except TimeoutError:
                if not scope.expired():
                    raise
                failure = timed_out
                break
            if scope.expired() or (deadline is not None and loop.time() >= deadline):
                failure = timed_out
                break
            if not isinstance(item, ImportRecord | ImportProblem):
                failure = "источник вернул элемент без типа ImportRecord или ImportProblem"
                break
            last = item.source if isinstance(item, ImportProblem) else item.external_ref
            place = f"{reader.title}: {last}"
            yield item
    except Exception as exc:
        failure = describe_error(exc)
    finally:
        if iterator is not None:
            try:
                async with asyncio.timeout_at(deadline):
                    await _close_source(iterator)
            except Exception as exc:
                if failure is None:
                    failure = describe_error(exc)
    if failure is not None:
        yield ImportProblem(place, failure)
