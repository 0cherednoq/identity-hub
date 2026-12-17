"""Модели HTTP импорта и обратимое представление двоичных значений в JSON."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from litestar.datastructures import UploadFile
from pydantic import BaseModel

from identity_hub.domain.credentials import CredentialInput
from identity_hub.domain.payloads import json_value, payload_input, restore_binary
from identity_hub.errors import ValidationFailed
from identity_hub.importing import ImportProblem, ImportRecord, OnExisting
from identity_hub.service import Service
from identity_hub.sources import AccountSource

type Label = str | int | float | bool


def _decode_object(value: dict[str, Any], schema: type[BaseModel] | None = None) -> dict[str, Any]:
    decoded = payload_input(schema, value) if schema is not None else restore_binary(value)
    if not isinstance(decoded, dict):
        raise ValidationFailed("Ожидался объект JSON")
    return decoded


def _credential_schema(service: Service, kind: str) -> type[BaseModel] | None:
    return service.credentials if kind == "default" else service.credential_kinds.get(kind)


@dataclass(slots=True)
class ImportCredentialData:
    kind: str
    value: dict[str, Any] = field(repr=False)
    name: str = "default"
    public_value: dict[str, Any] | None = None
    expires_at: datetime | None = None

    @classmethod
    def from_input(cls, item: CredentialInput, service: Service) -> ImportCredentialData:
        return cls(
            kind=item.kind,
            value=json_value(item.value, input_model=_credential_schema(service, item.kind)),
            name=item.name,
            public_value=json_value(item.public_value),
            expires_at=item.expires_at,
        )

    def to_input(self, service: Service) -> CredentialInput:
        return CredentialInput(
            kind=self.kind,
            value=_decode_object(self.value, _credential_schema(service, self.kind)),
            name=self.name,
            public_value=_decode_object(self.public_value) if self.public_value is not None else None,
            expires_at=self.expires_at,
        )


@dataclass(slots=True)
class ImportRecordData:
    external_ref: str
    id: UUID | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    profile: dict[str, Any] = field(default_factory=dict, repr=False)
    labels: dict[str, Label] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    note: str | None = None
    credentials: dict[str, Any] | None = field(default=None, repr=False)
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    links: dict[str, str] = field(default_factory=dict)
    proxy: str | None = field(default=None, repr=False)
    verifications: dict[str, str] = field(default_factory=dict)
    credential_records: list[ImportCredentialData] = field(default_factory=list, repr=False)
    clear: list[str] = field(default_factory=list)
    row: int | None = None

    def to_record(self, service: Service) -> ImportRecord:
        return ImportRecord(
            external_ref=self.external_ref,
            id=self.id,
            attributes=_decode_object(self.attributes, service.attributes),
            profile=_decode_object(self.profile, service.profile),
            labels=self.labels,
            tags=frozenset(self.tags),
            note=self.note,
            credentials=_decode_object(self.credentials, service.credentials)
            if self.credentials is not None
            else None,
            sessions={
                slot: _decode_object(value, service.session_slots.get(slot, service.session))
                for slot, value in self.sessions.items()
            },
            links=self.links,
            proxy=self.proxy,
            verifications=self.verifications,
            credential_records=tuple(item.to_input(service) for item in self.credential_records),
            clear=frozenset(self.clear),
        )


@dataclass(slots=True, kw_only=True)
class ImportSourceRecord(ImportRecordData):
    row: int

    @classmethod
    def from_record(cls, service: Service, record: ImportRecord, row: int) -> ImportSourceRecord:
        values = {item.name: getattr(record, item.name) for item in fields(ImportRecord)}
        values["tags"] = sorted(record.tags)
        values["clear"] = sorted(record.clear)
        for name in ("attributes", "profile", "credentials"):
            values[name] = json_value(values[name], input_model=getattr(service, name))
        values["sessions"] = {
            slot: json_value(service.session_input(slot, value), input_model=service.session_schema(slot))
            for slot, value in record.sessions.items()
        }
        values["credential_records"] = [
            ImportCredentialData.from_input(item, service) for item in record.credential_records
        ]
        return cls(row=row, **values)


@dataclass(slots=True)
class ImportSourceInfo:
    index: int
    title: str
    accepts: tuple[str, ...]
    options: dict[str, Any] | None

    @classmethod
    def from_source(cls, index: int, source: AccountSource) -> ImportSourceInfo:
        schema = source.options
        return cls(
            index, source.title, source.accepts, schema.model_json_schema() if schema is not None else None
        )


@dataclass(slots=True)
class ImportUpload:
    files: list[UploadFile] = field(default_factory=list)
    options: str | None = None


@dataclass(slots=True)
class ImportSourceResponse:
    records: list[ImportSourceRecord]
    problems: list[ImportProblem]


@dataclass(slots=True)
class ImportCheckRequest:
    service: str
    records: list[ImportRecordData]
    on_existing: OnExisting = OnExisting.SKIP

    def to_records(self, service: Service) -> list[ImportRecord]:
        return [item.to_record(service) for item in self.records]


@dataclass(slots=True)
class ImportExecuteRequest(ImportCheckRequest):
    merge_sessions: Literal["keep", "replace"] = "keep"
    verify_login: bool = True
    run_id: UUID | None = None


@dataclass(slots=True)
class ImportRunRequest(ImportExecuteRequest):
    batch_size: int = 500
    max_identities: int | None = None


@dataclass(slots=True)
class ImportStageRequest(ImportExecuteRequest):
    source: str = "http"
    labels: dict[str, Label] | None = None


@dataclass(slots=True)
class ImportStageResponse:
    id: UUID


@dataclass(slots=True)
class ImportCancelResponse:
    cancelled: bool
