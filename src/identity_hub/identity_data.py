"""Версионируемые данные по неймспейсам и журнал объявленных полей."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from pydantic_core import PydanticUndefined, to_jsonable_python

from identity_hub._space import SpaceBase
from identity_hub.domain.data import validate_json_payload, validate_model
from identity_hub.domain.field_changes import FieldChange, field_change
from identity_hub.domain.fields import DataNamespace, FieldInfo, check_namespace, field_annotation
from identity_hub.domain.payloads import model_from_payload, model_payload, payload_input
from identity_hub.errors import (
    ConcurrentModification,
    NotFound,
    OperationNotAllowed,
    ServiceTemplateUnavailable,
    ValidationFailed,
)
from identity_hub.service import Service
from identity_hub.store.base import DataRow, StoreTx

__all__ = ["DataRecord", "IdentityDataMixin"]


@dataclass(frozen=True, slots=True)
class DataRecord[M: BaseModel]:
    value: M
    schema_version: int
    version: int  # передаётся в save(expected_version=...) для оптимистической блокировки
    updated_at: datetime


class IdentityDataMixin(SpaceBase):
    async def _load_data[M: BaseModel](
        self, identity_id: UUID, namespace: str, schema: type[M], *, schema_version: int | None = None
    ) -> DataRecord[M] | None:
        """Прочитать неймспейс. Другая версия схемы — ValidationFailed (миграция — у пользователя)."""
        check_namespace(namespace)
        async with self._tx() as tx:
            identity = await self._identity(tx, identity_id)
            schema_version = await self._data_schema_version(
                identity.service, namespace, schema, schema_version
            )
            row = await tx.load_data(identity_id, namespace)
        return _data_record(namespace, schema, schema_version, row)

    async def _load_declared_data(self, identity_id: UUID) -> dict[str, DataRecord[BaseModel] | None]:
        """Прочитать значения всех неймспейсов, объявленных сервисом аккаунта."""
        async with self._tx() as tx:
            identity = await self._identity(tx, identity_id)
            try:
                service = await self.hub._resolve_service(identity.service, include_disabled=True)
            except NotFound:
                return {}
            records: dict[str, DataRecord[BaseModel] | None] = {}
            for name, declaration in service.data.items():
                spec = declaration if isinstance(declaration, DataNamespace) else DataNamespace(declaration)
                records[name] = _data_record(
                    name, spec.model, spec.version, await tx.load_data(identity_id, name)
                )
            return records

    async def _save_data(
        self,
        identity_id: UUID,
        namespace: str,
        value: BaseModel,
        *,
        expected_version: int | None,
        schema_version: int | None = None,
        actor: str = "system",
    ) -> int:
        """Записать неймспейс. `expected_version=None` — создать; иначе — версия из `load_data`.

        Возвращает новую версию; параллельное изменение — ConcurrentModification.
        Выполняется в транзакции пользователя, если она передана (ТЗ §7.2).
        """
        return await self._write_data(
            identity_id,
            namespace,
            value,
            expected_version=expected_version,
            schema_version=schema_version,
            actor=actor,
        )

    async def _patch_data(
        self,
        identity_id: UUID,
        namespace: str,
        changes: Mapping[str, Any],
        *,
        actor: str,
        expected_version: int | None = None,
        correction: bool = False,
        reason: str | None = None,
    ) -> int:
        return await self._write_data(
            identity_id,
            namespace,
            changes,
            expected_version=expected_version,
            actor=actor,
            correction=correction,
            reason=reason,
        )

    async def _write_data(
        self,
        identity_id: UUID,
        namespace: str,
        value: BaseModel | Mapping[str, Any],
        *,
        expected_version: int | None,
        actor: str,
        schema_version: int | None = None,
        correction: bool = False,
        reason: str | None = None,
    ) -> int:
        check_namespace(namespace)
        if not actor.strip():
            raise ValidationFailed("actor: требуется имя автора")
        async with self._tx() as tx:
            await tx.lock_identities([identity_id])
            identity = await self._identity(tx, identity_id)
            service = await self._data_service(identity.service)
            declared = _declaration(service, namespace)
            row = await tx.lock_data(identity_id, namespace)
            current_version = row.version if row is not None else None
            replacing = isinstance(value, BaseModel)
            if (replacing or expected_version is not None) and expected_version != current_version:
                raise ConcurrentModification("identity_data", f"{identity_id}/{namespace}", expected_version)

            if isinstance(value, BaseModel):
                schema_version = _schema_version(namespace, declared, type(value), schema_version)
                model = value
                if declared is not None:
                    model = validate_model(
                        declared.model, value.model_dump(round_trip=True), f"identity_data.{namespace}"
                    )
            else:
                if declared is None:
                    raise ValidationFailed(f"identity_data {namespace}: неймспейс не объявлен")
                schema_version = declared.version
                if row is not None and row.schema_version != schema_version:
                    raise ValidationFailed(
                        f"identity_data {namespace}: ожидалась версия схемы {schema_version}"
                    )
                raw = payload_input(declared.model, row.data) if row is not None else {}
                merged = _merge_patch(declared.model, raw, value)
                model = validate_model(declared.model, merged, f"identity_data.{namespace}")

            data = model_payload(model)
            validate_json_payload(data, f"identity_data.{namespace}")
            historical = (
                tuple(
                    field
                    for field in service.fields.values()
                    if field.source == "data" and field.namespace == namespace and field.history
                )
                if service is not None
                else ()
            )
            changes: list[FieldChange] = []
            if declared is not None and historical:
                changes = await _calculate_changes(
                    tx,
                    identity_id,
                    declared.model,
                    historical,
                    row.data if row is not None and row.schema_version == schema_version else {},
                    data,
                    value,
                    actor=actor,
                    correction=correction,
                    reason=reason,
                )
            version = await tx.save_data(identity_id, namespace, data, schema_version, current_version)
            if version is None:
                raise ConcurrentModification("identity_data", f"{identity_id}/{namespace}", expected_version)
            if changes:
                await tx.insert_field_changes(identity_id, identity.service, changes)
            return version

    async def _data_schema_version(
        self, service: str, namespace: str, model: type[BaseModel], version: int | None
    ) -> int:
        return _schema_version(
            namespace, _declaration(await self._data_service(service), namespace), model, version
        )

    async def _data_service(self, service: str) -> Service[Any, Any] | None:
        try:
            return await self.hub.resolve_service(service)
        except (NotFound, OperationNotAllowed, ServiceTemplateUnavailable):
            return None


def _declaration(service: Service[Any, Any] | None, namespace: str) -> DataNamespace | None:
    declaration = service.data.get(namespace) if service is not None else None
    if declaration is None or isinstance(declaration, DataNamespace):
        return declaration
    return DataNamespace(declaration)


def _schema_version(
    namespace: str, declared: DataNamespace | None, model: type[BaseModel], version: int | None
) -> int:
    if declared is None:
        return 1 if version is None else version
    if model is not declared.model:
        raise ValidationFailed(f"identity_data {namespace}: ожидалась модель {declared.model.__name__}")
    if version is not None and version != declared.version:
        raise ValidationFailed(f"identity_data {namespace}: ожидалась версия схемы {declared.version}")
    return declared.version


def _merge_patch(
    model: type[BaseModel], current: Mapping[str, Any], patch: Mapping[str, Any]
) -> dict[str, Any]:
    """Объединить поля вложенных моделей, сохранив остальные значения документа."""
    result = dict(current)
    for name, value in patch.items():
        if name not in model.model_fields:
            raise ValidationFailed(f"identity_data: неизвестное поле {name}")
        annotation, _ = field_annotation(model.model_fields[name].annotation)
        if isinstance(annotation, type) and issubclass(annotation, BaseModel) and isinstance(value, Mapping):
            previous = current.get(name)
            value = _merge_patch(annotation, previous if isinstance(previous, Mapping) else {}, value)
        result[name] = value
    return result


def _at_path(value: Any, path: tuple[str, ...]) -> Any:
    for name in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(name)
    return value


def _explicit(value: Any, path: tuple[str, ...]) -> bool:
    for name in path:
        if isinstance(value, BaseModel) and name in value.model_fields_set:
            value = getattr(value, name)
        elif isinstance(value, Mapping) and name in value:
            value = value[name]
        else:
            return False
    return True


def _default_value(model: type[BaseModel], path: tuple[str, ...], previous: Mapping[str, Any]) -> Any:
    for index, name in enumerate(path):
        field = model.model_fields[name]
        default = field.default
        if field.default_factory is not None:
            default = (
                field.get_default(call_default_factory=True, validated_data=dict(previous))
                if getattr(field, "default_factory_takes_validated_data", False)
                else field.get_default(call_default_factory=True)
            )
        if default is not PydanticUndefined and default is not None:
            return _at_path(to_jsonable_python(default), path[index + 1 :])
        annotation, _ = field_annotation(field.annotation)
        if not isinstance(annotation, type) or not issubclass(annotation, BaseModel):
            return None
        model = annotation
        nested = previous.get(name)
        previous = nested if isinstance(nested, Mapping) else {}
    return None


async def _calculate_changes(
    tx: StoreTx,
    identity_id: UUID,
    model: type[BaseModel],
    fields: tuple[FieldInfo, ...],
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    explicit: BaseModel | Mapping[str, Any],
    *,
    actor: str,
    correction: bool,
    reason: str | None,
) -> list[FieldChange]:
    existing = await tx.fields_with_history(identity_id, [field.key for field in fields])
    changes = []
    for field in fields:
        before, after = _at_path(old, field.path), _at_path(new, field.path)
        change = field_change(
            field,
            before,
            after,
            explicit=_explicit(explicit, field.path),
            has_history=field.key in existing,
            default=(
                _default_value(model, field.path, old)
                if before is not None and after is not None and before != after and field.key not in existing
                else None
            ),
            actor=actor,
            correction=correction,
            reason=reason,
        )
        if change is not None:
            changes.append(change)
    return changes


def _data_record[M: BaseModel](
    namespace: str, schema: type[M], schema_version: int, row: DataRow | None
) -> DataRecord[M] | None:
    if row is None:
        return None
    if row.schema_version != schema_version:
        raise ValidationFailed(
            f"identity_data {namespace}: версия схемы {row.schema_version}, ожидалась {schema_version}"
        )
    try:
        value = model_from_payload(schema, row.data)
    except PydanticValidationError as exc:
        raise ValidationFailed(f"identity_data {namespace} не соответствует схеме", exc.errors()) from None
    return DataRecord(value, row.schema_version, row.version, row.updated_at)
