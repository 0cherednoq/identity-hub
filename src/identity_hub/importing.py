"""Импорт аккаунтов (ТЗ FR-2.4–2.7, G-4.4).

Записи проверяются схемами сервиса **до** обращения к БД, пишутся пачками
(по умолчанию 500) в отдельных транзакциях; пачки независимы. Отчёт: created / updated / skipped / failed.
"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from pydantic import BaseModel

from identity_hub._ids import new_id
from identity_hub._space import SpaceBase, logger, require_actor_and_reason
from identity_hub.acceptance import AcceptPolicy
from identity_hub.domain.credentials import CredentialInput
from identity_hub.domain.data import normalize_tag
from identity_hub.domain.payloads import payload_dict, payload_input, restore_binary, reveal
from identity_hub.domain.regions import Observation
from identity_hub.enums import AuthState, ChangeSource, Lifecycle, SessionStatus
from identity_hub.errors import IdentityHubError, NotFound, ValidationFailed, describe_error
from identity_hub.events import EventDraft
from identity_hub.service import Service
from identity_hub.sources import _close_source, _file_importer, _iter_file_records
from identity_hub.store.base import (
    IdentityRow,
    ImportItemResult,
    NewCredentialRow,
    NewIdentityRows,
    NewImportItem,
    NewImportRun,
    NewSessionRow,
    SpaceRef,
    StoreTx,
)

if TYPE_CHECKING:
    from identity_hub.hub import IdentityHub
    from identity_hub.identities import PreparedCredential, PreparedIdentity

__all__ = [
    "BatchHook",
    "ImportCheckRecord",
    "ImportCheckReport",
    "ImportFieldError",
    "ImportProblem",
    "ImportRecord",
    "ImportReport",
    "ImportRunner",
    "ImportingMixin",
    "OnExisting",
]

BatchHook = Callable[..., Awaitable[None]]
"""Хук пачки импорта `(session, created_ids[, revisions])`.

`on_batch` вызывается внутри транзакции пачки: `session` — её сессия, исключение откатывает
пачку. Новый трёхаргументный вариант получает `revisions: dict[UUID, int]` для всех созданных
и обновлённых identity; двухаргументный контракт сохраняется. `on_batch_committed` — после
фиксации, в отдельной транзакции (FR-2.7).
"""


@dataclass(slots=True)
class ImportRecord:
    """Одна запись импорта. Данные валидируются схемами сервиса до обращения к БД.

    `links` — роль → `"<service>:<external_ref>"` или `external_ref` того же сервиса (D-118),
    в том числе аккаунт из той же пачки. `sessions` — слот → данные сессии; `proxy` — URL прокси
    (дедупликация по fingerprint). `verifications` — фактор → начальное состояние (например, `"verified"`).
    """

    external_ref: str
    id: UUID | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)
    profile: Mapping[str, Any] = field(default_factory=dict, repr=False)
    labels: Mapping[str, str | int | float | bool] = field(default_factory=dict)
    tags: frozenset[str] = frozenset()
    note: str | None = None
    # секреты не попадают в repr: запись импорта печатают в логах и трассировках (R2-S14)
    credentials: Mapping[str, Any] | None = field(default=None, repr=False)
    sessions: Mapping[str, BaseModel | Mapping[str, Any]] = field(default_factory=dict, repr=False)
    links: Mapping[str, str] = field(default_factory=dict)
    proxy: str | None = field(default=None, repr=False)
    verifications: Mapping[str, str] = field(default_factory=dict)
    # записи credentials кроме default — только новому аккаунту (IMP-09, D-217)
    credential_records: Sequence[CredentialInput] = field(default=(), repr=False)
    clear: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ImportProblem:
    """Ошибка чтения с местом в источнике: имя файла, путь или номер строки."""

    source: str
    message: str


class OnExisting(StrEnum):
    SKIP = "skip"
    UPDATE_SESSION = "update_session"
    MERGE = "merge"
    FAIL = "fail"
    UPDATE = "update"


@dataclass
class ImportReport:
    created: list[UUID] = field(default_factory=list)
    updated: list[UUID] = field(default_factory=list)
    created_revisions: dict[UUID, int] = field(default_factory=dict)
    updated_revisions: dict[UUID, int] = field(default_factory=dict)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (external_ref, причина)
    failed: list[tuple[str, str]] = field(default_factory=list)
    hook_failed: list[list[UUID]] = field(default_factory=list)  # пачки, для которых хук упал — повторить
    merge_details: list[tuple[str, str]] = field(default_factory=list)
    # нормализованный ref → id обновлённой identity: фоновый импорт сопоставляет исход по ref (R2-F07)
    updated_refs: dict[str, UUID] = field(default_factory=dict, repr=False)

    @property
    def total(self) -> int:
        return len(self.created) + len(self.updated) + len(self.skipped) + len(self.failed)


@dataclass(frozen=True, slots=True)
class ImportFieldError:
    """Ошибка поля; пустой путь означает ошибку записи целиком."""

    path: str
    message: str


@dataclass(frozen=True, slots=True)
class ImportCheckRecord:
    """Результат подготовки записи. Причина совпадает с кратким отказом в отчёте импорта."""

    external_ref: str
    match: Literal["new", "existing", "duplicate", "other_space"] | None
    identity_id: UUID | None = None
    errors: tuple[ImportFieldError, ...] = ()
    reason: str | None = None
    changed_fields: tuple[str, ...] = ()


@dataclass(slots=True)
class ImportCheckReport:
    """Результаты записей в порядке чтения и проблемы, отданные самим источником."""

    records: list[ImportCheckRecord] = field(default_factory=list)
    problems: list[ImportProblem] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _ImportCandidate:
    unique_ref: str
    explicit_id: UUID | None
    links: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class _ImportMatch:
    identity_id: UUID
    by_ref: bool
    other_space: bool = False

    def rejection(self, mode: OnExisting) -> str | None:
        if self.other_space:
            return "аккаунт платформы уже в другом пространстве (FR-2.2)"
        if mode is OnExisting.FAIL:
            return "уже существует"
        return None


@dataclass
class _Prepared:
    record: ImportRecord
    prepared: PreparedIdentity
    proxy: Any = None  # NewProxy
    managed_proxy: bool = False
    current: IdentityRow | None = None

    def candidate(self) -> _ImportCandidate:
        return _ImportCandidate(self.prepared.row.unique_ref, self.record.id, self.record.links)


_UPDATE_FIELDS = ("attributes", "labels", "note", "profile", "tags")
_NO_UPDATE = "нет изменений"


@dataclass
class _UpdatePlan:
    values: dict[str, Any]
    credentials: list[PreparedCredential] = field(repr=False)
    sessions: list[str]

    def related_fields(self) -> set[str]:
        return {name for name in ("credentials", "sessions") if getattr(self, name)}

    @property
    def fields(self) -> set[str]:
        return self.values.keys() | self.related_fields()


def _has_value(value: Any) -> bool:
    return value is not None and value != "" and value != {} and value != []


def _update_fields(
    svc: Service, record: ImportRecord, current: IdentityRow | None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any], set[str], str | None]:
    clear: dict[str, set[str]] = {}
    for path in record.clear:
        if path == "note":
            continue
        name, _, key = path.partition(".")
        if name not in {"attributes", "profile", "labels", "tags"} or not key:
            raise ValidationFailed(
                "clear: ожидается note, profile.<ключ>, attributes.<ключ>, labels.<ключ> или tags.<тег>"
            )
        clear.setdefault(name, set()).add(key)

    mappings: dict[str, dict[str, Any] | None] = {}
    for name in ("attributes", "profile", "labels"):
        incoming = {k: v for k, v in (getattr(record, name) or {}).items() if _has_value(v)}
        removed = clear.get(name, set())
        if current is not None and not incoming and not removed and name != "labels":
            mappings[name] = None  # Схема поля понадобится, только если его меняют.
            continue
        existing: Mapping[str, Any] = getattr(current, name) if current is not None else {}
        if current is not None and name != "labels":
            # Хранимые байты возвращаются в форму, которую принимает схема сервиса.
            existing = payload_input(getattr(svc, name), existing)
        merged = {**existing, **incoming}
        mappings[name] = {k: v for k, v in merged.items() if k not in removed}
    tags = {normalize_tag(tag) for tag in record.tags or () if tag}
    if current is not None:
        tags.update(current.tags)
    removed_tags = {normalize_tag(tag) for tag in clear.get("tags", ())}
    note = None if "note" in record.clear else record.note or (current.note if current else None)
    return (
        mappings["attributes"],
        mappings["profile"],
        mappings["labels"] or {},
        tags - removed_tags,
        note,
    )


class ImportingMixin(SpaceBase):
    async def _import_many(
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
        actor: str = "import",
        run_id: UUID | None = None,
        max_identities: int | None = 3,
        on_batch: BatchHook | None = None,
        proxy_binding: Literal["policy", "trusted"] = "policy",
        proxy_binding_reason: str | None = None,
        _use_default_accept: bool = True,
    ) -> ImportReport:
        """Импорт потока записей (FR-2.4). Идемпотентен: повтор кладёт записи в `skipped`.

        `max_identities` — ёмкость прокси, которые импорт создаёт из `ImportRecord.proxy`.
        """
        actor, proxy_binding_reason = _proxy_binding_options(proxy_binding, actor, proxy_binding_reason)
        svc = await self.hub.resolve_service(service)
        accept_policy = (
            accept if accept is not None else (svc.default_accept if _use_default_accept else None)
        )
        if verify_sessions is None:
            verify_sessions = accept_policy is not None
        elif accept_policy is not None and not verify_sessions:
            logger.warning(
                "import acceptance for service %s uses verify_sessions=False; existing sessions skip login",
                svc.name,
            )
        mode = OnExisting(on_existing)
        if merge_sessions not in {"keep", "replace"}:
            raise ValidationFailed("merge_sessions: keep или replace")
        if max_identities is not None and max_identities < 1:
            raise ValidationFailed("max_identities ≥ 1")
        report = ImportReport()
        batch: list[ImportRecord] = []
        async with _record_stream(records) as stream:
            async for record in stream:
                if isinstance(record, ImportProblem):
                    report.failed.append((record.source, record.message))
                    continue
                batch.append(record)
                if len(batch) >= batch_size:
                    await self._import_batch(
                        svc,
                        batch,
                        mode,
                        verify_sessions,
                        on_batch_committed,
                        actor,
                        report,
                        run_id,
                        max_identities,
                        merge_sessions,
                        on_batch=on_batch,
                        accept=accept_policy,
                        proxy_binding=proxy_binding,
                        proxy_binding_reason=proxy_binding_reason,
                    )
                    batch = []
        if batch:
            await self._import_batch(
                svc,
                batch,
                mode,
                verify_sessions,
                on_batch_committed,
                actor,
                report,
                run_id,
                max_identities,
                merge_sessions,
                on_batch=on_batch,
                accept=accept_policy,
                proxy_binding=proxy_binding,
                proxy_binding_reason=proxy_binding_reason,
            )
        return report

    async def _import_files(
        self,
        *,
        service: Service | str,
        paths: Iterable[str | Path],
        base_dir: str | Path | None = None,
        max_bytes: int | None = None,
        **kwargs: Any,
    ) -> ImportReport:
        """Импорт файлов импортёрами сервиса (`.session`, tdata, JSON с cookies — FR-2.6).

        Файл без импортёра, вне `base_dir`, больше `max_bytes` и файл, который импортёр не смог
        прочитать, попадают в `failed` под именем файла; остальные файлы импортируются.
        """
        if max_bytes is not None and max_bytes < 1:
            raise ValidationFailed("max_bytes ≥ 1")
        svc = await self.hub.resolve_service(service)
        report = ImportReport()
        for raw in paths:
            path, problem = _check_file(Path(raw), base_dir, max_bytes)
            if problem is not None:
                report.failed.append((path.name, problem))
                continue
            importer = _file_importer(svc.importers, path)
            if importer is None:
                report.failed.append((path.name, "нет импортёра для файла"))
                continue
            try:
                records = [record async for record in _iter_file_records(importer, path)]
            except Exception as exc:
                # текст ошибки чтения содержит путь и фрагменты файла: в отчёт — только тип
                logger.warning("импортёр не прочитал файл %s: %s", path.name, describe_error(exc))
                report.failed.append((path.name, describe_error(exc)))
                continue
            _merge(report, await self._import_many(service=svc, records=records, **kwargs))
        return report

    # --------------------------------------------------------- пачка

    async def _stage_import(
        self,
        *,
        service: Service | str,
        records: Iterable[ImportRecord],
        source: str,
        on_existing: OnExisting | str = OnExisting.SKIP,
        merge_sessions: Literal["keep", "replace"] = "keep",
        verify_sessions: bool = False,
        labels: Mapping[str, str | int | float | bool] | None = None,
        actor: str = "import",
        run_id: UUID | None = None,
        proxy_binding: Literal["policy", "trusted"] = "policy",
        proxy_binding_reason: str | None = None,
    ) -> UUID:
        """Сохранить возобновляемый импорт без исходного файла."""
        actor, proxy_binding_reason = _proxy_binding_options(proxy_binding, actor, proxy_binding_reason)
        svc = await self.hub.resolve_service(service)
        mode = OnExisting(on_existing)
        if merge_sessions not in {"keep", "replace"}:
            raise ValidationFailed("merge_sessions: keep или replace")
        batch_labels = dict(labels or {})
        explicit_ids: set[UUID] = set()
        staged: list[ImportRecord] = []
        for record in records:
            if record.id is not None:
                explicit_ids.add(record.id)
            staged.append(
                replace(
                    record,
                    id=record.id or new_id(),
                    labels={**(record.labels or {}), **batch_labels},
                )
            )
        if not staged:
            from identity_hub.errors import ValidationFailed

            raise ValidationFailed("import must contain at least one record")
        if len(staged) > 10_000:
            from identity_hub.errors import ValidationFailed

            raise ValidationFailed("import exceeds the 10000 record limit")
        refs = [record.external_ref for record in staged]
        if len(refs) != len(set(refs)):
            from identity_hub.errors import ValidationFailed

            raise ValidationFailed("import contains duplicate external_ref values")
        import_id = run_id or new_id()
        async with self._tx() as tx:
            existing_ids = (
                {row.id for row in await tx.get_identities(list(explicit_ids))}
                if mode is OnExisting.UPDATE and explicit_ids
                else set()
            )
            items = [
                NewImportItem(
                    position=position,
                    payload=payload_dict(
                        {
                            **_record_payload(record, mode),
                            "_proxy_binding": {"mode": proxy_binding, "reason": proxy_binding_reason},
                            "_merge_sessions": merge_sessions,
                            **({"_update_existing": True} if record.id in existing_ids else {}),
                        }
                    ),
                )
                for position, record in enumerate(staged, start=1)
            ]
            created = await tx.create_import_run(
                NewImportRun(
                    id=import_id,
                    service=svc.name,
                    actor=actor,
                    source=source[:256],
                    on_existing=mode.value,
                    verify_sessions=verify_sessions,
                    labels=batch_labels,
                    total=len(items),
                ),
                items,
            )
        if not created:
            from identity_hub.errors import AlreadyExists

            raise AlreadyExists("import_run", import_id)
        return import_id

    async def _cancel_import(self, run_id: UUID) -> bool:
        """Request cancellation; an in-flight batch is allowed to finish."""
        async with self._tx() as tx:
            return await tx.request_import_cancel(run_id) is not None

    def _prepare_import_record(
        self,
        svc: Service,
        record: ImportRecord,
        seen: set[str],
        verify_sessions: bool,
        max_identities: int | None,
        proxy_binding: Literal["policy", "trusted"],
        mode: OnExisting,
        current: IdentityRow | None = None,
    ) -> _Prepared | None:
        from identity_hub.identities import prepare_identity

        key = svc.normalize_external_ref(record.external_ref)
        if key in seen:
            return None
        seen.add(key)  # повтор определяется по нормализованной ссылке (IMP-08)
        if record.clear and mode is not OnExisting.UPDATE:
            raise ValidationFailed("clear доступен только при on_existing=update")
        attributes: Mapping[str, Any] | None
        profile: Mapping[str, Any] | None
        labels: Mapping[str, Any]
        tags: Iterable[str]
        if mode is OnExisting.UPDATE:
            attributes, profile, labels, tags, note = _update_fields(svc, record, current)
            sessions = {slot: value for slot, value in (record.sessions or {}).items() if _has_value(value)}
            credentials = record.credentials or None
        else:
            attributes, profile, labels, tags, note = (
                record.attributes,
                record.profile,
                record.labels,
                record.tags,
                record.note,
            )
            sessions = dict(record.sessions)
            credentials = record.credentials
        auth = AuthState.NO_SESSION
        if "default" in sessions and not verify_sessions:
            auth = AuthState.AUTHENTICATED
        prepared = prepare_identity(
            self,
            svc,
            external_ref=record.external_ref,
            _normalized_ref=key,
            identity_id=record.id,
            credentials=credentials,
            credential_records=record.credential_records,
            sessions=sessions,
            attributes=attributes,
            profile=profile,
            labels=labels,
            tags=tags,
            note=note,
            lifecycle=Lifecycle.PROVISIONING,  # FR-2.5
            auth_state=auth,
            _existing=current,
        )
        if current is None:
            for factor in record.verifications:
                svc.verification(factor)
        proxy = None
        if record.proxy and current is None:
            policy = svc.proxy_policy
            if (
                policy is not None
                and policy.binding is not None
                and policy.binding.mode == "deferred"
                and proxy_binding != "trusted"
            ):
                raise ValidationFailed("proxy binding: confirmation_required")
            pool = svc.proxy_policy.group if svc.proxy_policy else "import"
            proxy = self._prepare_proxy(  # type: ignore[attr-defined]
                record.proxy, pool, None, None, None, None, None, max_identities, None
            )
        return _Prepared(record, prepared, proxy, current=current)

    async def _check_import(
        self,
        *,
        service: Service | str,
        records: Iterable[ImportRecord | ImportProblem] | AsyncIterable[ImportRecord | ImportProblem],
        on_existing: OnExisting | str,
    ) -> ImportCheckReport:
        svc = await self.hub.resolve_service(service)
        mode = OnExisting(on_existing)
        report = ImportCheckReport()
        candidates: dict[int, _ImportCandidate] = {}
        matches: dict[str, _ImportMatch] = {}
        seen: set[str] = set()
        async with _record_stream(records) as stream:
            async for record in stream:
                if isinstance(record, ImportProblem):
                    report.problems.append(record)
                    continue
                ref = record.external_ref
                fields: tuple[str, ...] = ()
                try:
                    if mode is OnExisting.UPDATE:
                        item, fields = await self._check_update_record(svc, record, seen, matches)
                    else:
                        item = self._prepare_import_record(svc, record, seen, False, 3, "policy", mode)
                except Exception as exc:
                    report.records.append(
                        ImportCheckRecord(ref, None, errors=_field_errors(exc), reason=_record_error(exc))
                    )
                    continue
                if item is None:
                    report.records.append(ImportCheckRecord(ref, "duplicate", reason="дубликат в пачке"))
                    continue
                candidate = item.candidate()
                # Для поиска после чтения нужны только ключи и связи, а не подготовленные секреты.
                candidates[len(report.records)] = replace(candidate, links=dict(candidate.links))
                report.records.append(ImportCheckRecord(ref, "new", changed_fields=fields))
        if not candidates:
            return report
        async with self._check_import_tx() as tx:
            if mode is not OnExisting.UPDATE:
                matches = await self._find_import_matches(tx, svc, candidates.values())
            unlinkable = await self._unresolved_links(tx, svc, candidates.values(), matches)
        for index, candidate in candidates.items():
            row = report.records[index]
            match = matches.get(candidate.unique_ref)
            if match is not None:
                reason = match.rejection(mode)
                errors = (
                    ()
                    if reason is None
                    else (ImportFieldError("external_ref" if match.by_ref else "id", reason),)
                )
                if reason is None and mode is OnExisting.UPDATE and not row.changed_fields:
                    reason = _NO_UPDATE if match.by_ref else "уже существует по id"
                report.records[index] = replace(
                    row,
                    match="other_space" if match.other_space else "existing",
                    identity_id=None if match.other_space else match.identity_id,
                    errors=errors,
                    reason=reason,
                )
            elif (role := unlinkable.get(candidate.unique_ref)) is not None:
                report.records[index] = replace(
                    row,
                    errors=(ImportFieldError(f"links.{role}", "связанный аккаунт не найден"),),
                    reason=_missing_link_reason(role),
                )
        return report

    async def _check_update_record(
        self, svc: Service, record: ImportRecord, seen: set[str], matches: dict[str, _ImportMatch]
    ) -> tuple[_Prepared | None, tuple[str, ...]]:
        key = svc.normalize_external_ref(record.external_ref)
        if key in seen:
            return None, ()
        candidate = _ImportCandidate(key, record.id, record.links)
        async with self._check_import_tx() as tx:
            matches.update(await self._find_import_matches(tx, svc, [candidate]))
            current = None
            match = matches.get(key)
            if match is not None and match.by_ref and not match.other_space:
                current = await self._identity(tx, match.identity_id)
            item = self._prepare_import_record(
                svc, record, seen, False, 3, "policy", OnExisting.UPDATE, current
            )
            if item is None or current is None:
                return item, ()
            plan = await self._plan_update(tx, current, item)
            return item, tuple(sorted(plan.fields))

    @asynccontextmanager
    async def _check_import_tx(self) -> AsyncIterator[StoreTx]:
        try:
            space = await self.hub._space_ref(self.slug, self._title, self._space_id)
        except NotFound:
            if not self._create:
                raise
            # Поиск по ref видит все пространства. Для ещё не созданного хватит временного ключа.
            space = SpaceRef(self._space_id or new_id(), self.slug, self._title or self.slug)
        async with self.hub._store.transaction(space) as tx:
            yield tx

    async def _find_import_matches(
        self, tx: StoreTx, svc: Service, ready: Iterable[_ImportCandidate]
    ) -> dict[str, _ImportMatch]:
        existing = await _find_import_refs(tx, ((svc.name, item.unique_ref) for item in ready))
        ids = [item.explicit_id for item in ready if item.explicit_id is not None]
        by_id = await tx.existing_identities(ids)
        matches: dict[str, _ImportMatch] = {}
        for item in ready:
            found = existing.get((svc.name, item.unique_ref))
            if found is not None:
                matches[item.unique_ref] = _ImportMatch(
                    found[0], by_ref=True, other_space=found[1] != tx.space.id
                )
            elif item.explicit_id is not None and item.explicit_id in by_id:
                matches[item.unique_ref] = _ImportMatch(item.explicit_id, by_ref=False)
        return matches

    def _prepare_import_batch(
        self,
        svc: Service,
        batch: list[ImportRecord],
        mode: OnExisting,
        verify_sessions: bool,
        report: ImportReport,
        max_identities: int | None,
        proxy_binding: Literal["policy", "trusted"],
        current: Mapping[str, IdentityRow],
    ) -> list[_Prepared]:
        ready: list[_Prepared] = []
        seen: set[str] = set()
        for record in batch:
            try:
                item = self._prepare_import_record(
                    svc,
                    record,
                    seen,
                    verify_sessions,
                    max_identities,
                    proxy_binding,
                    mode,
                    current.get(record.external_ref),
                )
            except Exception as exc:
                # Ошибка записи не мешает обработке остальных (R2-F05).
                report.failed.append((record.external_ref, _record_error(exc)))
                continue
            if item is None:
                report.skipped.append((record.external_ref, "дубликат в пачке"))
            else:
                ready.append(item)
        return ready

    async def _import_batch(
        self,
        svc: Service,
        batch: list[ImportRecord],
        mode: OnExisting,
        verify_sessions: bool,
        hook: BatchHook | None,
        actor: str,
        report: ImportReport,
        run_id: UUID | None,
        max_identities: int | None = 3,
        merge_sessions: str = "keep",
        *,
        on_batch: BatchHook | None = None,
        accept: AcceptPolicy | None = None,
        proxy_binding: Literal["policy", "trusted"] = "policy",
        proxy_binding_reason: str | None = None,
    ) -> None:
        ready: list[_Prepared] = []
        if mode is not OnExisting.UPDATE:
            ready = self._prepare_import_batch(
                svc, batch, mode, verify_sessions, report, max_identities, proxy_binding, {}
            )
            if not ready:
                return

        created: list[UUID] = []
        created_items: list[_Prepared] = []
        updated: list[UUID] = []
        skipped: list[tuple[str, str]] = []
        failed: list[tuple[str, str]] = []
        revisions: dict[UUID, int] = {}
        try:
            async with self._tx(own=True) as tx:
                if mode is OnExisting.UPDATE:
                    ready, matches = await self._prepare_update_batch(
                        tx, svc, batch, verify_sessions, report, max_identities, proxy_binding
                    )
                    if not ready:
                        return
                else:
                    matches = await self._find_import_matches(tx, svc, [item.candidate() for item in ready])
                candidates = [item.candidate() for item in ready]
                if mode in {OnExisting.UPDATE_SESSION, OnExisting.MERGE}:
                    # обновляемые identity — одной блокировкой по возрастанию id (IMP-14): иначе
                    # две пачки с общими ref держат FOR SHARE и взаимно ждут повышения до UPDATE
                    await tx.lock_identities(
                        [
                            match.identity_id
                            for match in matches.values()
                            if match.by_ref and not match.other_space
                        ]
                    )
                inserted: dict[str, UUID] = {}
                to_link: list[_Prepared] = []
                fresh: list[_Prepared] = []  # новые аккаунты пачки: вставляются вместе
                unlinkable = await self._unresolved_links(tx, svc, candidates, matches)
                for item in ready:
                    row = item.prepared.row
                    match = matches.get(row.unique_ref)
                    if match is not None:
                        await self._existing_record(
                            tx,
                            svc,
                            item,
                            match,
                            mode,
                            verify_sessions,
                            updated,
                            skipped,
                            failed,
                            report,
                            merge_sessions,
                            actor,
                        )
                        continue
                    if row.unique_ref in unlinkable:
                        # несуществующая связь отклоняет только свою запись (R2-F08)
                        failed.append(
                            (
                                row.external_ref,
                                _missing_link_reason(unlinkable[row.unique_ref]),
                            )
                        )
                        continue
                    fresh.append(item)
                # I6.3: аккаунты пачки и их дочерние строки вставляются одной серией SQL
                now = await tx.now()
                accepted = set(
                    await tx.insert_identities([_identity_rows(item.prepared, now) for item in fresh])
                )
                targets = await self._import_proxy_targets(tx, svc, fresh, accepted, failed, updated)
                binding_drafts: list[EventDraft] = []
                for item in fresh:
                    row = item.prepared.row
                    if row.id not in accepted:
                        continue
                    if item.proxy is not None:
                        proxy_id = targets[row.id]
                        if item.managed_proxy:
                            from identity_hub.proxy_allocator import rebind

                            await rebind(
                                tx,
                                row.id,
                                proxy_id,
                                source="trusted_import" if proxy_binding == "trusted" else "import",
                            )
                        else:
                            await tx.bind_proxy(row.id, proxy_id, None)
                            await tx.adjust_proxy_load(proxy_id, 1)
                        if item.managed_proxy or proxy_binding == "trusted":
                            target = await tx.get_proxy(proxy_id)
                            assert target is not None
                            binding_drafts.append(
                                EventDraft(
                                    "proxy.binding.changed",
                                    actor=actor,
                                    service=svc.name,
                                    identity_id=row.id,
                                    proxy_id=proxy_id,
                                    data={
                                        "from_proxy_id": None,
                                        "to_proxy_id": str(proxy_id),
                                        "reason": f"trusted import: {proxy_binding_reason}"
                                        if proxy_binding == "trusted"
                                        else "identity imported",
                                        "pool": target.pool,
                                    },
                                )
                            )
                    for factor, state in item.record.verifications.items():
                        await self._initial_verification(tx, row.id, factor, state, actor)
                    inserted[row.unique_ref] = row.id
                    created.append(row.id)
                    created_items.append(item)
                    if item.record.links:
                        to_link.append(item)
                await self._import_links(tx, svc, to_link, inserted)
                # первые значения полей с историей всей пачки — одним запросом
                from identity_hub.identities import initial_field_changes

                await tx.insert_field_changes_many(
                    initial_field_changes([item.prepared for item in created_items], actor=actor)
                )
                if created_items:
                    # события всей пачки одним вызовом: счётчики поднимаются одним запросом
                    await self._emit(
                        tx,
                        *(
                            draft
                            for item in created_items
                            for draft in _registered_drafts(svc, item.prepared, actor)
                        ),
                    )
                if binding_drafts:
                    await self._emit(tx, *binding_drafts)
                from identity_hub.proxy_finalization import finalize

                # У новой identity без managed proxy нет прежнего active ledger (FK).
                # Existing rows проверяются всегда: Service policy могла измениться, а pool
                # override старой пары хранится в ledger независимо от текущего Service.
                managed_created = {item.prepared.row.id for item in created_items if item.managed_proxy}
                for identity_id in sorted({*managed_created, *updated}):
                    await finalize(self, tx, identity_id, actor=actor, reason="identity_import")
                if created and accept is not None:
                    await tx.enqueue_acceptance(created, accept.dump())
                if created or updated:  # пачка из одних обновлений тоже видна в событиях (R2-F24)
                    await self._emit(
                        tx,
                        EventDraft(
                            "identity.imported",
                            actor=actor,
                            service=svc.name,
                            data={
                                "count": len(created),
                                "updated": len(updated),
                                "skipped": len(skipped),
                                **({"run_id": str(run_id)} if run_id is not None else {}),
                            },
                        ),
                    )
                changed_ids = [*created, *updated]
                if changed_ids:
                    revisions = {row.id: row.revision for row in await tx.get_identities(changed_ids)}
                if on_batch is not None and (created or (updated and _hook_accepts_revisions(on_batch))):
                    # хук приложения в транзакции пачки: его исключение откатывает пачку целиком
                    await _call_batch_hook(
                        on_batch,
                        getattr(tx, "session", None),
                        list(created),
                        revisions,
                    )
        except Exception as exc:
            # Текст чужого исключения в лог и отчёт не идёт: в нём бывают параметры SQL и секреты.
            # Сообщения ошибок библиотеки безопасны по контракту (S-8) и объясняют причину отказа.
            logger.warning("пачка импорта отклонена целиком: %s", describe_error(exc))
            detail = f": {exc}" if isinstance(exc, IdentityHubError) else ""
            reason = f"пачка отклонена: {describe_error(exc)}{detail}"[:500]
            if mode is OnExisting.UPDATE and not ready:
                report.failed.extend((record.external_ref, reason) for record in batch)
            else:
                report.failed.extend((p.record.external_ref, reason) for p in ready)
            return
        report.created.extend(created)
        report.updated.extend(updated)
        report.created_revisions.update({identity_id: revisions[identity_id] for identity_id in created})
        report.updated_revisions.update({identity_id: revisions[identity_id] for identity_id in updated})
        report.skipped.extend(skipped)
        report.failed.extend(failed)
        if hook is not None and created:
            await self._run_hook(hook, created, report)

    async def _prepare_update_batch(
        self,
        tx: StoreTx,
        svc: Service,
        batch: list[ImportRecord],
        verify_sessions: bool,
        report: ImportReport,
        max_identities: int | None,
        proxy_binding: Literal["policy", "trusted"],
    ) -> tuple[list[_Prepared], dict[str, _ImportMatch]]:
        candidates: dict[str, _ImportCandidate] = {}
        keys: dict[str, str] = {}
        for record in batch:
            try:
                key = svc.normalize_external_ref(record.external_ref)
            except Exception:
                continue  # Общая подготовка вернёт ошибку записи.
            keys[record.external_ref] = key
            candidates.setdefault(key, _ImportCandidate(key, record.id, record.links))
        matches = await self._find_import_matches(tx, svc, candidates.values())
        local = {key: m.identity_id for key, m in matches.items() if m.by_ref and not m.other_space}
        await tx.lock_identities(list(local.values()))
        rows = {row.id: row for row in await tx.get_identities(list(local.values()))}
        current = {
            ref: rows[identity_id] for ref, key in keys.items() if (identity_id := local.get(key)) in rows
        }
        return self._prepare_import_batch(
            svc, batch, OnExisting.UPDATE, verify_sessions, report, max_identities, proxy_binding, current
        ), matches

    async def _existing_record(
        self,
        tx: Any,
        svc: Service,
        item: _Prepared,
        match: _ImportMatch,
        mode: OnExisting,
        verify_sessions: bool,
        updated: list[UUID],
        skipped: list[tuple[str, str]],
        failed: list[tuple[str, str]],
        report: ImportReport,
        merge_sessions: str,
        actor: str,
    ) -> None:
        ref = item.record.external_ref
        if (reason := match.rejection(mode)) is not None:
            failed.append((ref, reason))
            return
        if mode is OnExisting.UPDATE:
            if not match.by_ref:
                skipped.append((ref, "уже существует по id"))
                return
            current = item.current
            if current is None:
                failed.append((ref, "аккаунт не найден"))
                return
            plan = await self._plan_update(tx, current, item)
            if not plan.fields:
                skipped.append((ref, _NO_UPDATE))
                return
            await self._write_update(tx, current, item.prepared, plan, verify_sessions, actor)
            updated.append(current.id)
            report.updated_refs[item.prepared.row.unique_ref] = current.id
            return
        if mode is OnExisting.MERGE:
            if not match.by_ref:
                skipped.append((ref, "уже существует по id"))
                return
            changed, details = await self._merge_existing(
                tx,
                match.identity_id,
                item,
                merge_sessions=merge_sessions,
            )
            report.merge_details.extend((ref, detail) for detail in details)
            if changed:
                updated.append(match.identity_id)
                report.updated_refs[item.prepared.row.unique_ref] = match.identity_id
            else:
                skipped.append((ref, details[0] if details else "полный дубликат"))
            return
        if mode is OnExisting.SKIP or not match.by_ref or not item.prepared.sessions:
            skipped.append((ref, "уже существует"))
            return
        identity_id = match.identity_id
        await self._write_import_sessions(
            tx, identity_id, item.prepared, item.prepared.sessions, verify_sessions
        )
        updated.append(identity_id)
        report.updated_refs[item.prepared.row.unique_ref] = identity_id

    async def _write_import_sessions(
        self,
        tx: StoreTx,
        identity_id: UUID,
        prepared: PreparedIdentity,
        slots: Iterable[str],
        verify_sessions: bool,
        *,
        check_fencing: bool = False,
    ) -> None:
        fencing = await tx.current_fencing(identity_id, lock=True)
        for slot in slots:
            written = await tx.put_session(
                identity_id,
                slot,
                prepared.sessions[slot],
                fencing=fencing or 0,
                expires_at=prepared.session_expirations.get(slot),
                value_fingerprint=prepared.session_fingerprints.get(slot),
            )
            if written is None and check_fencing:
                raise ValidationFailed("update session lost its fencing boundary")
        from identity_hub.state import DEFAULT_SLOT, apply_region_change

        if DEFAULT_SLOT in slots:
            # verify_sessions: новая сессия не считается рабочей, пока её не проверит вход или проба —
            # как у создаваемых записей (R2-F07)
            target = AuthState.NO_SESSION if verify_sessions else AuthState.AUTHENTICATED
            await apply_region_change(
                self,
                tx,
                identity_id,
                "auth",
                DEFAULT_SLOT,
                Observation(
                    target,
                    observed_at=await tx.now(),
                    source=ChangeSource.IMPORT,
                    actor="import",
                ),
            )

    async def _plan_update(self, tx: StoreTx, current: IdentityRow, item: _Prepared) -> _UpdatePlan:
        prepared = item.prepared
        values = {
            name: getattr(prepared.row, name)
            for name in _UPDATE_FIELDS
            if getattr(current, name) != getattr(prepared.row, name)
        }
        credentials, _ = await self._plan_merge_credentials(tx, current.id, prepared)
        sessions: list[str] = []
        for slot, payload in prepared.sessions.items():
            stored = await tx.get_session_record(current.id, slot)
            if stored is None or stored[:2] != (payload, SessionStatus.ACTIVE):
                sessions.append(slot)
        return _UpdatePlan(values, credentials, sessions)

    async def _write_update(
        self,
        tx: StoreTx,
        current: IdentityRow,
        prepared: PreparedIdentity,
        plan: _UpdatePlan,
        verify_sessions: bool,
        actor: str,
    ) -> None:
        from identity_hub.identities import _write_identity_changes

        await self._write_merge_credentials(tx, current.id, plan.credentials)
        if plan.sessions:
            await self._write_import_sessions(
                tx, current.id, prepared, plan.sessions, verify_sessions, check_fencing=True
            )
        await _write_identity_changes(
            self, tx, current, plan.values, actor, related_fields=plan.related_fields()
        )

    async def _unresolved_links(
        self,
        tx: StoreTx,
        svc: Service,
        ready: Iterable[_ImportCandidate],
        matches: Mapping[str, _ImportMatch],
    ) -> dict[str, str]:
        """Записи пачки, чью связь не с кем создать: `unique_ref → роль`.

        Цель связи — identity в БД этого пространства или запись той же пачки, которая сама
        будет создана. Отказ записи может лишить цели другую запись, поэтому проход повторяется.
        """
        creatable = {item.unique_ref for item in ready if item.unique_ref not in matches}
        pending = [item for item in ready if item.links and item.unique_ref in creatable]
        if not pending:
            return {}
        wanted = {self._link_ref(svc, target) for item in pending for target in item.links.values()}
        known = await _find_import_refs(tx, sorted(wanted))
        in_db = {key for key, found in known.items() if found[1] == tx.space.id}
        rejected: dict[str, str] = {}
        changed = True
        while changed:
            changed = False
            for item in pending:
                ref = item.unique_ref
                if ref in rejected:
                    continue
                for role, target in item.links.items():
                    key = self._link_ref(svc, target)
                    in_batch = key[0] == svc.name and key[1] in creatable and key[1] not in rejected
                    if key not in in_db and not in_batch:
                        rejected[ref] = role
                        changed = True
                        break
        return rejected

    async def _merge_existing(
        self,
        tx: Any,
        identity_id: UUID,
        item: _Prepared,
        *,
        merge_sessions: str,
    ) -> tuple[bool, list[str]]:
        """Добавить существующей identity новые значения, не меняя её состояния (D-319)."""
        prepared = item.prepared
        credentials, details = await self._plan_merge_credentials(tx, identity_id, prepared)
        await self._write_merge_credentials(tx, identity_id, credentials)
        changed = bool(credentials)

        fencing = await tx.current_fencing(identity_id, lock=True)
        for slot, payload in prepared.sessions.items():
            fingerprint = prepared.session_fingerprints[slot]
            history = await tx.session_history(identity_id, slot)
            current = next((row for row in reversed(history) if row.status != SessionStatus.REVOKED), None)
            if (
                current is not None
                and current.value_fingerprint is not None
                and current.value_fingerprint == fingerprint
            ):
                details.append(f"session {slot}: дубликат")
                continue
            if current is not None and current.status == SessionStatus.ACTIVE and merge_sessions == "keep":
                details.append(f"session {slot}: активная сохранена")
                continue
            written = await tx.put_session(
                identity_id,
                slot,
                payload,
                fencing=fencing or 0,
                expires_at=prepared.session_expirations.get(slot),
                mode="replace" if current is not None else "in_place",
                value_fingerprint=fingerprint,
            )
            if written is None:
                raise ValidationFailed("merge session lost its fencing boundary")
            changed = True
            details.append(f"session {slot}: добавлена")
        return changed, details

    async def _plan_merge_credentials(
        self, tx: StoreTx, identity_id: UUID, prepared: PreparedIdentity
    ) -> tuple[list[PreparedCredential], list[str]]:
        from identity_hub.identities import PreparedCredential

        values: list[PreparedCredential] = []
        if prepared.credentials is not None and prepared.credential_fingerprint is not None:
            values.append(
                PreparedCredential(
                    "default", "default", prepared.credentials, None, None, prepared.credential_fingerprint
                )
            )
        values.extend(prepared.credential_records)
        if not values:
            return [], []

        names_by_kind: dict[str, set[str]] = {}
        fingerprints: dict[tuple[str, str], str] = {}
        for row in await tx.list_credentials(identity_id):
            names_by_kind.setdefault(row.kind, set()).add(row.name)
            if row.value_fingerprint is not None:
                fingerprints.setdefault((row.kind, row.value_fingerprint), row.name)

        additions: list[PreparedCredential] = []
        details: list[str] = []
        for value in values:
            kind, name = value.kind, value.name
            key = kind, value.value_fingerprint
            if (duplicate := fingerprints.get(key)) is not None:
                details.append(f"credentials {kind}/{duplicate}: дубликат")
                continue
            names = names_by_kind.setdefault(kind, set())
            if name in names:
                name = self._merge_credential_name(value.value_fingerprint, names)
            additions.append(replace(value, name=name))
            names.add(name)
            fingerprints[key] = name
            details.append(f"credentials {kind}/{name}: добавлено")
        return additions, details

    @staticmethod
    async def _write_merge_credentials(
        tx: StoreTx, identity_id: UUID, credentials: Iterable[PreparedCredential]
    ) -> None:
        for value in credentials:
            await tx.put_credential(
                identity_id,
                value.kind,
                value.name,
                value.payload,
                public_value=value.public_value,
                expires_at=value.expires_at,
                value_fingerprint=value.value_fingerprint,
            )

    @staticmethod
    def _merge_credential_name(fingerprint: str, occupied: set[str]) -> str:
        base = f"import-{fingerprint[:16]}"
        if base not in occupied:
            return base
        suffix = 2
        while f"{base}-{suffix}" in occupied:
            suffix += 1
        return f"{base}-{suffix}"

    async def _import_proxy_targets(
        self,
        tx: Any,
        svc: Service,
        fresh: list[_Prepared],
        accepted: set[UUID],
        failed: list[tuple[str, str]],
        updated: Sequence[UUID] = (),
    ) -> dict[UUID, UUID]:
        """Все новые identity уже вставлены; proxy блокируются до проверки и записи назначений."""
        items = sorted(
            (item for item in fresh if item.proxy is not None and item.prepared.row.id in accepted),
            key=lambda item: item.proxy.fingerprint,
        )
        rows = await tx.insert_proxies([item.proxy for item in items]) if items else []
        targets = {item.prepared.row.id: row.id for item, (row, _) in zip(items, rows, strict=True)}
        wanted = {self._link_ref(svc, target) for item in fresh for target in item.record.links.values()}
        # Цели связей тоже берутся до proxy: FK не должен ждать их удаления под proxy-lock.
        known = await tx.find_by_refs(sorted(wanted)) if wanted else {}
        from identity_hub.proxy_allocator import lock_identity_proxy_rows

        await tx.lock_identities(
            sorted({*accepted, *updated, *(found[0] for found in known.values() if found[1] == tx.space.id)})
        )
        # Новые identity уже вставлены нами, чужих назначений у них быть не может.
        await lock_identity_proxy_rows(tx, updated, additional_proxy_ids=targets.values())
        rejected = {
            item.prepared.row.unique_ref: "id занят другим аккаунтом"
            for item in fresh
            if item.prepared.row.id not in accepted
        }
        remaining: dict[UUID, int | None] = {}
        managed: dict[UUID, bool] = {}
        for item in fresh:
            identity = item.prepared.row
            proxy_id = targets.get(identity.id)
            if proxy_id is None:
                continue
            if proxy_id not in remaining:
                proxy = await tx.get_proxy(proxy_id)
                group = await tx.proxy_group(proxy.pool)
                managed[proxy_id] = group is not None and group.capacity_accounting == "allocations"
                occupied = proxy.bound_count
                if managed[proxy_id]:
                    occupied += proxy.reserved_count + proxy.draining_count
                remaining[proxy_id] = (
                    proxy.max_identities - occupied if proxy.max_identities is not None else None
                )
                if managed[proxy_id] and not proxy.issuable:
                    remaining[proxy_id] = 0
            item.managed_proxy = managed[proxy_id]
            capacity = remaining[proxy_id]
            if capacity is not None:
                if capacity < 1:
                    rejected[identity.unique_ref] = "прокси: нет свободной ёмкости (max_identities)"
                else:
                    remaining[proxy_id] = capacity - 1
        # Отказ ёмкости у цели связи отклоняет зависимые записи, сохраняя независимые.
        changed = True
        while changed:
            changed = False
            for item in fresh:
                ref = item.prepared.row.unique_ref
                if ref in rejected:
                    continue
                for role, target in item.record.links.items():
                    service_name, target_ref = self._link_ref(svc, target)
                    if service_name == svc.name and target_ref in rejected:
                        rejected[ref] = f"связь {role}: связанный аккаунт не импортирован"
                        changed = True
                        break
        for item in fresh:
            identity = item.prepared.row
            if identity.unique_ref in rejected:
                if identity.id in accepted:
                    await tx.delete_identity(identity.id)  # Назначений и событий для неё ещё нет.
                    accepted.remove(identity.id)
                failed.append((identity.external_ref, rejected[identity.unique_ref]))
        return targets

    async def _initial_verification(
        self, tx: Any, identity_id: UUID, factor: str, state: str, actor: str
    ) -> None:
        from identity_hub.verifications import apply_verification

        now = await tx.now()
        await apply_verification(
            self,
            tx,
            identity_id,
            factor,
            lambda flow, s, verified, _now: flow.reconcile(
                s, Observation(state, observed_at=now, source=ChangeSource.IMPORT, actor=actor), now
            ),
            actor=actor,
        )

    async def _import_links(
        self, tx: Any, svc: Service, items: list[_Prepared], inserted: dict[str, UUID]
    ) -> None:
        """Связи по external_ref: сначала из этой пачки, затем из БД (FR-2.4)."""
        if not items:
            return
        wanted: set[tuple[str, str]] = set()
        for item in items:
            for target in item.record.links.values():
                wanted.add(self._link_ref(svc, target))
        known = await tx.find_by_refs(sorted(wanted))
        for item in items:
            resolved: dict[str, UUID] = {}
            for role, target in item.record.links.items():
                service_name, ref = self._link_ref(svc, target)
                linked = inserted.get(ref) if service_name == svc.name else None
                if linked is None:
                    found = known.get((service_name, ref))
                    if found is None or found[1] != tx.space.id:
                        raise IdentityHubError(f"связь {role}: аккаунт {service_name}:{ref} не найден")
                    linked = found[0]
                await tx.insert_link(item.prepared.row.id, role, linked)
                resolved[role] = linked
            item.prepared = replace(item.prepared, links=resolved)

    def _link_ref(self, svc: Service, target: str) -> tuple[str, str]:
        """Ссылка `[service:]external_ref` → (сервис, нормализованный ref целевого сервиса)."""
        prefix, sep, rest = target.partition(":")
        if sep and prefix in {s.name for s in self.hub.services}:
            return prefix, self.hub.service(prefix).normalize_external_ref(rest)
        return svc.name, svc.normalize_external_ref(target)

    async def _run_hook(self, hook: BatchHook, created: list[UUID], report: ImportReport) -> None:
        sessionmaker = getattr(self.hub._store, "sessionmaker", None)
        try:
            if sessionmaker is None:
                await hook(None, list(created))
                return
            async with sessionmaker() as session, session.begin():
                await hook(session, list(created))
        except Exception:
            logger.exception("on_batch_committed упал; пачка сохранена, повторите хук для этих id")
            report.hook_failed.append(list(created))


class ImportRunner:
    """Dispatcher pump for committed, resumable admin import batches."""

    def __init__(
        self,
        hub: IdentityHub,
        *,
        batch_size: int = 100,
        claim_for: timedelta = timedelta(minutes=5),
    ) -> None:
        self.hub = hub
        self.batch_size = batch_size
        self.claim_for = claim_for
        self.worker = f"import:{id(self):x}"

    async def run_once(self) -> int:
        processed = 0
        for ref in await self.hub._store.maintenance_spaces():
            try:
                processed += await self._run_space(ref)
            except Exception as exc:
                # сбой одного пространства не останавливает импорт остальных (R2-F05)
                logger.error("фоновый импорт пространства %s не выполнен: %s", ref.slug, describe_error(exc))
        return processed

    async def _run_space(self, ref: Any) -> int:
        handle = self.hub.space(ref.slug, ref.title, space_id=ref.id)
        async with handle._tx(own=True) as tx:
            runs = await tx.active_import_runs(limit=1)
            if not runs:
                return 0
            run = runs[0]
            if run.state == "cancelling":
                await tx.request_import_cancel(run.id)
                return 0
            claimed = await tx.claim_import_items(
                run.id,
                worker=self.worker,
                limit=self.batch_size,
                claim_for=self.claim_for,
            )
        if not claimed:
            return 0
        results = await self._process_isolated(handle, run, claimed)
        if not results:
            return 0
        async with handle._tx(own=True) as tx:
            await tx.finish_import_items(run.id, results)
        return len(results)

    async def _process_isolated(
        self, handle: ImportingMixin, run: Any, claimed: list[Any]
    ) -> list[ImportItemResult]:
        """Обработать пачку; при сбое — по одному элементу, чтобы один не задерживал остальные.

        Элемент, обработка которого падает, остаётся захваченным и повторяется после истечения
        захвата; на третьем захвате он помечается `failed` (`staged_item_failed`).
        """
        try:
            return await self._process(handle, run, claimed)
        except Exception as exc:
            logger.warning("пачка фонового импорта %s не обработана: %s", run.id, describe_error(exc))
        results: list[ImportItemResult] = []
        for item in claimed:
            try:
                results.extend(await self._process(handle, run, [item]))
            except Exception as exc:
                if item.claim_token < MAX_ITEM_CLAIMS:
                    continue  # повторится, когда истечёт захват
                results.append(
                    ImportItemResult(
                        item.position,
                        item.claim_token,
                        "failed",
                        error_code="staged_item_failed",
                        error=describe_error(exc),  # только тип: текст бывает с данными записи
                    )
                )
        return results

    async def _process(self, handle: ImportingMixin, run: Any, claimed: list[Any]) -> list[ImportItemResult]:
        records: list[tuple[Any, ImportRecord]] = []
        results: list[ImportItemResult] = []
        import_options: set[tuple[str, str | None, str]] = set()
        for item in claimed:
            try:
                raw = item.payload
                options = raw.get("_proxy_binding", {"mode": "policy", "reason": None})
                mode, reason = options["mode"], options["reason"]
                _proxy_binding_options(mode, run.actor, reason)
                merge_sessions = raw.get("_merge_sessions", "keep")
                if merge_sessions not in {"keep", "replace"}:
                    raise ValidationFailed("merge_sessions: keep или replace")
                records.append((item, _payload_record(raw)))
                import_options.add((mode, reason, merge_sessions))
            except Exception as exc:
                results.append(
                    ImportItemResult(
                        item.position,
                        item.claim_token,
                        "failed",
                        error_code="staged_payload_invalid",
                        error=f"staged payload cannot be read ({type(exc).__name__})",
                    )
                )
        pending: list[tuple[Any, ImportRecord]] = []
        async with handle._tx(own=True) as tx:
            for item, record in records:
                existing = await tx.get_identity(record.id) if record.id is not None else None
                if (
                    existing is not None
                    and not item.payload.get("_update_existing")
                    and (run.on_existing == OnExisting.UPDATE or not record.clear)
                    and existing.service == run.service
                    and existing.normalized_ref
                    == (await handle.hub.resolve_service(run.service)).normalize_external_ref(
                        record.external_ref
                    )
                ):
                    results.append(
                        ImportItemResult(
                            item.position,
                            item.claim_token,
                            "created",
                            identity_id=existing.id,
                            external_ref=record.external_ref,
                        )
                    )
                else:
                    pending.append((item, record))
        if not pending:
            return results
        if len(import_options) != 1:
            raise ValidationFailed("параметры записей фонового импорта различаются")
        proxy_binding, proxy_binding_reason, merge_sessions = next(iter(import_options))
        report = await handle._import_many(
            service=run.service,
            records=[record for _, record in pending],
            batch_size=len(pending),
            on_existing=run.on_existing,
            merge_sessions=merge_sessions,
            verify_sessions=run.verify_sessions,
            actor=run.actor,
            run_id=run.id,
            _use_default_accept=False,
            proxy_binding=proxy_binding,  # type: ignore[arg-type] # Проверено _proxy_binding_options.
            proxy_binding_reason=proxy_binding_reason,
        )
        created = set(report.created)
        skipped = {external_ref: reason for external_ref, reason in report.skipped}
        failed = {external_ref: reason for external_ref, reason in report.failed}
        service = await handle.hub.resolve_service(run.service)
        for item, record in pending:
            identity_id = record.id
            # id записи сгенерирован при stage и с существующей identity не совпадает:
            # обновление сопоставляется по нормализованному ref (R2-F07)
            existing_id = _updated_id(report, service, record)
            if identity_id in created:
                outcome = "created"
                reason = None
                code = None
            elif existing_id is not None:
                outcome = "updated"
                identity_id = existing_id
                reason = None
                code = None
            elif record.external_ref in skipped:
                outcome = "skipped"
                reason = skipped[record.external_ref]
                code = "already_exists"
            else:
                outcome = "failed"
                reason = failed.get(record.external_ref, "record did not produce an import outcome")
                code = "record_rejected"
            results.append(
                ImportItemResult(
                    item.position,
                    item.claim_token,
                    outcome,
                    identity_id=identity_id if outcome in {"created", "updated"} else None,
                    external_ref=record.external_ref,
                    error_code=code,
                    error=reason,
                )
            )
        return results


MAX_ITEM_CLAIMS = 3
"""На каком по счёту захвате элемент фонового импорта, обработка которого падает, помечается `failed`."""


async def _find_import_refs(
    tx: StoreTx, refs: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], tuple[UUID, UUID]]:
    result: dict[tuple[str, str], tuple[UUID, UUID]] = {}
    for chunk in batched(refs, 5000):
        result.update(await tx.find_by_refs(chunk))
    return result


def _missing_link_reason(role: str) -> str:
    return f"связь {role}: связанный аккаунт не найден"


def _field_errors(exc: Exception) -> tuple[ImportFieldError, ...]:
    if not isinstance(exc, ValidationFailed):
        return (ImportFieldError("", _record_error(exc)),)
    errors = exc.errors or [str(exc)]
    result = []
    for error in errors:
        path, sep, message = str(error).partition(": ")
        result.append(ImportFieldError(path, message) if sep else ImportFieldError("", path))
    return tuple(result)


def _record_error(exc: Exception) -> str:
    """Причина отказа записи для отчёта: сообщение библиотеки или только тип чужого исключения."""
    return str(exc) if isinstance(exc, IdentityHubError) else describe_error(exc)


def _check_file(path: Path, base_dir: str | Path | None, max_bytes: int | None) -> tuple[Path, str | None]:
    """Путь с учётом `base_dir` и причина отказа: вне `base_dir`, нет файла, больше `max_bytes`."""
    if base_dir is not None:
        root = Path(base_dir).resolve()
        path = (root / path).resolve()
        if not path.is_relative_to(root):
            return path, "файл вне base_dir"
    if max_bytes is not None:
        size = _path_size(path)
        if size is None:
            return path, "файл не найден"
        if size > max_bytes:
            return path, "файл больше max_bytes"
    return path, None


def _path_size(path: Path) -> int | None:
    """Размер файла или суммарный размер файлов каталога (tdata); нет пути — None."""
    try:
        if path.is_dir():
            return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
        return path.stat().st_size
    except OSError:
        return None


def _merge(report: ImportReport, part: ImportReport) -> None:
    report.created.extend(part.created)
    report.updated.extend(part.updated)
    report.created_revisions.update(part.created_revisions)
    report.updated_revisions.update(part.updated_revisions)
    report.skipped.extend(part.skipped)
    report.failed.extend(part.failed)
    report.hook_failed.extend(part.hook_failed)
    report.merge_details.extend(part.merge_details)
    report.updated_refs.update(part.updated_refs)


def _hook_accepts_revisions(hook: BatchHook) -> bool:
    try:
        inspect.signature(hook).bind(None, [], {})
    except (TypeError, ValueError):
        return False
    return True


async def _call_batch_hook(
    hook: BatchHook,
    session: Any,
    created: list[UUID],
    revisions: dict[UUID, int],
) -> None:
    if _hook_accepts_revisions(hook):
        await hook(session, created, dict(revisions))
    else:
        await hook(session, created)


def _updated_id(report: ImportReport, service: Service, record: ImportRecord) -> UUID | None:
    try:
        return report.updated_refs.get(service.normalize_external_ref(record.external_ref))
    except Exception:
        return None


def _proxy_binding_options(mode: str, actor: str, reason: str | None) -> tuple[str, str | None]:
    if not isinstance(mode, str) or mode not in {"policy", "trusted"}:
        raise ValidationFailed("proxy_binding: policy или trusted")
    if mode == "trusted":
        return require_actor_and_reason(actor, reason, "доверенное назначение proxy при импорте")
    if reason is not None:
        raise ValidationFailed("proxy_binding_reason требует proxy_binding=trusted")
    return actor, None


def _record_payload(record: ImportRecord, mode: OnExisting) -> dict[str, Any]:
    return {
        "external_ref": record.external_ref,
        "id": str(record.id) if record.id is not None else None,
        "attributes": dict(record.attributes or {}),
        "profile": dict(record.profile or {}),
        "labels": dict(record.labels),
        "tags": sorted(record.tags or ()),
        "note": record.note,
        "credentials": dict(record.credentials) if record.credentials is not None else None,
        "sessions": {
            key: _session_payload(value)
            for key, value in (record.sessions or {}).items()
            if mode is not OnExisting.UPDATE or _has_value(value)
        },
        "links": dict(record.links),
        "proxy": record.proxy,
        "verifications": dict(record.verifications),
        **({"clear": sorted(record.clear)} if record.clear else {}),
        # секреты записей — в том же payload, что и credentials (D-217)
        "credential_records": [
            {
                "kind": item.kind,
                "name": item.name,
                "value": reveal(
                    item.value.model_dump(round_trip=True)
                    if isinstance(item.value, BaseModel)
                    else item.value
                ),
                "public_value": dict(item.public_value) if item.public_value is not None else None,
                "expires_at": item.expires_at.isoformat() if item.expires_at is not None else None,
            }
            for item in record.credential_records
        ],
    }


def _payload_record(value: Mapping[str, Any]) -> ImportRecord:
    value = restore_binary(dict(value))
    raw_id = value.get("id")
    return ImportRecord(
        external_ref=str(value["external_ref"]),
        id=UUID(str(raw_id)) if raw_id else None,
        attributes=dict(value.get("attributes") or {}),
        profile=dict(value.get("profile") or {}),
        labels=dict(value.get("labels") or {}),
        tags=frozenset(value.get("tags") or ()),
        note=value.get("note"),
        credentials=dict(value["credentials"]) if value.get("credentials") is not None else None,
        sessions={key: dict(item) for key, item in (value.get("sessions") or {}).items()},
        links={str(key): str(item) for key, item in (value.get("links") or {}).items()},
        proxy=value.get("proxy"),
        verifications={str(key): str(item) for key, item in (value.get("verifications") or {}).items()},
        clear=frozenset(value.get("clear") or ()),
        credential_records=tuple(
            CredentialInput(
                kind=str(item["kind"]),
                value=dict(item["value"]),
                name=str(item["name"]),
                public_value=dict(item["public_value"]) if item.get("public_value") is not None else None,
                expires_at=datetime.fromisoformat(item["expires_at"]) if item.get("expires_at") else None,
            )
            for item in value.get("credential_records") or ()
        ),
    )


def _session_payload(value: BaseModel | Mapping[str, Any]) -> dict[str, Any]:
    from identity_hub.formats import BrowserSession, Cookies

    if isinstance(value, Cookies):
        value = BrowserSession(cookies=value)
    if isinstance(value, BaseModel):
        converted = reveal(value.model_dump(round_trip=True))
        if not isinstance(converted, dict):
            raise ValidationFailed("сессия импорта должна сериализоваться в JSON-объект")
        return converted
    return dict(value)


@asynccontextmanager
async def _record_stream(
    records: Iterable[ImportRecord | ImportProblem] | AsyncIterable[ImportRecord | ImportProblem],
) -> AsyncIterator[AsyncIterator[ImportRecord | ImportProblem]]:
    if isinstance(records, AsyncIterable):
        stream = aiter(records)
        try:
            yield stream
        except BaseException:
            # Отмена возможна и между чтениями, пока потребитель записывает пачку.
            try:
                await _close_source(stream)
            except Exception as exc:
                logger.warning("поток импорта не закрыт: %s", describe_error(exc))
            raise
    else:
        yield _aiter_sync(records)


async def _aiter_sync(
    records: Iterable[ImportRecord | ImportProblem],
) -> AsyncIterator[ImportRecord | ImportProblem]:
    for record in records:
        yield record


def _identity_rows(prepared: Any, now: datetime) -> NewIdentityRows:
    """Собрать аккаунт и его дочерние строки для пакетной вставки (`I6.3`)."""
    from identity_hub.domain.regions import RegionState
    from identity_hub.state import DEFAULT_SLOT

    return NewIdentityRows(
        identity=prepared.row,
        credentials=prepared.credentials,
        credential_fingerprint=prepared.credential_fingerprint,
        credential_records=tuple(
            NewCredentialRow(
                record.kind,
                record.name,
                record.payload,
                public_value=record.public_value,
                expires_at=record.expires_at,
                value_fingerprint=record.value_fingerprint,
            )
            for record in prepared.credential_records
        ),
        sessions=tuple(
            NewSessionRow(
                slot,
                payload,
                expires_at=prepared.session_expirations.get(slot),
                value_fingerprint=prepared.session_fingerprints.get(slot),
            )
            for slot, payload in prepared.sessions.items()
        ),
        regions=(
            (
                "standing",
                "",
                RegionState(state=prepared.row.standing, changed_at=now, change_source=ChangeSource.IMPORT),
            ),
            (
                "auth",
                DEFAULT_SLOT,
                RegionState(
                    state=prepared.row.auth_state, changed_at=now, change_source=ChangeSource.IMPORT
                ).record_auth_entry(now),
            ),
        ),
        links=tuple(prepared.links.items()),
    )


def _registered_drafts(svc: Any, prepared: Any, actor: str) -> list[EventDraft]:
    """События регистрации аккаунта и его связей — те же, что у одиночного пути."""
    return [
        EventDraft(
            "identity.registered",
            actor=actor,
            service=svc.name,
            identity_id=prepared.row.id,
            data={
                "external_ref": prepared.row.external_ref,
                "lifecycle": prepared.row.lifecycle,
                "auth": prepared.row.auth_state,
                "tags": prepared.row.tags,
                "labels": prepared.row.labels,
                "links": {role: str(target) for role, target in prepared.links.items()},
            },
        ),
        *(
            EventDraft(
                "identity.linked",
                actor=actor,
                service=svc.name,
                identity_id=prepared.row.id,
                data={"role": role, "linked_identity_id": str(target)},
            )
            for role, target in prepared.links.items()
        ),
    ]
