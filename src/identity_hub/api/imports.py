"""`space.imports` — импорт внешних данных: пачки, частичный успех, отчёт (IMP-23, D-144).

Импорт отличается от `identities.create_many`: пачки коммитятся независимо, ошибка записи не
роняет пачку, identity всегда создаётся в `provisioning` (FR-2.5), есть `on_existing`,
ссылки по ref, прокси и начальные верификации. Для атомарного создания — `create_many`.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterable, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from pydantic import BaseModel

from identity_hub.acceptance import AcceptPolicy
from identity_hub.api._base import Namespace
from identity_hub.errors import NotFound
from identity_hub.importing import (
    BatchHook,
    ImportCheckReport,
    ImportProblem,
    ImportRecord,
    ImportReport,
    OnExisting,
)
from identity_hub.service import Service
from identity_hub.sources import Upload, _read_source

if TYPE_CHECKING:
    from identity_hub.read.admin_state import ImportRunInfo

__all__ = ["Imports"]


class Imports(Namespace):
    """Импорт identity: `space.imports`."""

    __slots__ = ()

    async def run(
        self,
        *,
        service: Service | str,
        records: Iterable[ImportRecord | ImportProblem] | AsyncIterable[ImportRecord | ImportProblem],
        batch_size: int = 500,
        on_existing: OnExisting | str = OnExisting.SKIP,
        merge_sessions: str = "keep",
        verify_sessions: bool | None = None,
        accept: AcceptPolicy | None = None,
        on_batch_committed: BatchHook | None = None,
        actor: str,
        run_id: UUID | None = None,
        max_identities: int | None = 3,
        on_batch: BatchHook | None = None,
        proxy_binding: Literal["policy", "trusted"] = "policy",
        proxy_binding_reason: str | None = None,
    ) -> ImportReport:
        """Импортировать поток записей пачками по `batch_size`, каждая — своя транзакция.

        `on_batch(session, created)` вызывается внутри транзакции пачки перед фиксацией: строки
        приложения, записанные через `session`, появляются одной фиксацией с identity. Его
        исключение откатывает пачку — её записи попадают в `failed`, остальные пачки идут дальше.
        Вариант `on_batch(session, created, revisions)` дополнительно получает отображение
        identity → revision для всех созданных и обновлённых строк этой пачки.
        `on_batch_committed` вызывается после фиксации в отдельной транзакции.

        `on_existing="update"` применяет только переданные непустые поля и явную очистку
        через `ImportRecord.clear`. Повтор без изменений попадает в `skipped`. Негодная запись —
        в `failed` с причиной, остальные импортируются. `ImportProblem` добавляется в `failed`
        парой `(source, message)`. `max_identities` — ёмкость прокси, создаваемых из
        `ImportRecord.proxy` (по умолчанию 3, явное `None` снимает общий предел).
        Запись сверх ёмкости прокси отклоняется.
        """
        return await self._space._import_many(
            service=service,
            records=records,
            batch_size=batch_size,
            on_existing=on_existing,
            merge_sessions=merge_sessions,
            verify_sessions=verify_sessions,
            accept=accept,
            on_batch_committed=on_batch_committed,
            actor=actor,
            run_id=run_id,
            max_identities=max_identities,
            on_batch=on_batch,
            proxy_binding=proxy_binding,
            proxy_binding_reason=proxy_binding_reason,
        )

    async def check(
        self,
        *,
        service: Service | str,
        records: Iterable[ImportRecord | ImportProblem] | AsyncIterable[ImportRecord | ImportProblem],
        on_existing: OnExisting | str = OnExisting.SKIP,
    ) -> ImportCheckReport:
        """Проверить записи и совпадения без записи. Для `update` заполнить `changed_fields`."""
        return await self._space._check_import(service=service, records=records, on_existing=on_existing)

    async def run_files(
        self,
        *,
        service: Service | str,
        paths: Iterable[str | Path],
        batch_size: int = 500,
        on_existing: OnExisting | str = OnExisting.SKIP,
        merge_sessions: str = "keep",
        verify_sessions: bool | None = None,
        accept: AcceptPolicy | None = None,
        on_batch_committed: BatchHook | None = None,
        actor: str,
        run_id: UUID | None = None,
        max_identities: int | None = 3,
        base_dir: str | Path | None = None,
        max_bytes: int | None = None,
        on_batch: BatchHook | None = None,
        proxy_binding: Literal["policy", "trusted"] = "policy",
        proxy_binding_reason: str | None = None,
    ) -> ImportReport:
        """Прочитать файлы импортёрами `Service.importers` и импортировать; параметры — как у `run`.

        `base_dir` — относительные пути считаются от него, путь за его пределами (в том числе через
        `..` или абсолютный) попадает в `failed`. `max_bytes` — файл (каталог — суммарно) больше
        лимита в `failed`, не читается. Пути из внешнего ввода передавайте только с `base_dir`.
        """
        return await self._space._import_files(
            service=service,
            paths=paths,
            base_dir=base_dir,
            max_bytes=max_bytes,
            batch_size=batch_size,
            on_existing=on_existing,
            merge_sessions=merge_sessions,
            verify_sessions=verify_sessions,
            accept=accept,
            on_batch_committed=on_batch_committed,
            actor=actor,
            run_id=run_id,
            max_identities=max_identities,
            on_batch=on_batch,
            proxy_binding=proxy_binding,
            proxy_binding_reason=proxy_binding_reason,
        )

    def read_source(
        self,
        *,
        service: Service | str,
        source: int | str,
        upload: Upload | None = None,
        options: Mapping[str, Any] | BaseModel | None = None,
        timeout: float | None = 60.0,
    ) -> AsyncGenerator[ImportRecord | ImportProblem, None]:
        """Читать источник по индексу с нуля или названию. Предел чтения задаётся в секундах."""
        return _read_source(
            self._space.hub,
            service=service,
            source=source,
            upload=upload or Upload(),
            options=options,
            read_timeout=timeout,
        )

    async def stage(
        self,
        *,
        service: Service | str,
        records: Iterable[ImportRecord],
        source: str,
        on_existing: OnExisting | str = OnExisting.SKIP,
        merge_sessions: Literal["keep", "replace"] = "keep",
        verify_sessions: bool = False,
        labels: Mapping[str, str | int | float | bool] | None = None,
        actor: str,
        run_id: UUID | None = None,
        proxy_binding: Literal["policy", "trusted"] = "policy",
        proxy_binding_reason: str | None = None,
    ) -> UUID:
        """Сохранить импорт до 10 000 записей в JSON; обработает диспетчер. Возвращает id прогона."""
        return await self._space._stage_import(
            service=service,
            records=records,
            source=source,
            on_existing=on_existing,
            merge_sessions=merge_sessions,
            verify_sessions=verify_sessions,
            labels=labels,
            actor=actor,
            run_id=run_id,
            proxy_binding=proxy_binding,
            proxy_binding_reason=proxy_binding_reason,
        )

    async def get(self, run_id: UUID) -> ImportRunInfo:
        """Состояние фонового прогона этого пространства или `NotFound`."""
        info = await self._space._import_run(run_id)
        if info is None:
            raise NotFound("import_run", run_id)
        return info

    async def cancel(self, run_id: UUID) -> bool:
        """Запросить отмену; пачка, которая уже обрабатывается, доводится до конца."""
        return await self._space._cancel_import(run_id)
