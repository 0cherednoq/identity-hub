"""Версионируемые данные по неймспейсам и журнал объявленных полей."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from pydantic.fields import FieldInfo as ModelFieldInfo
from pydantic_core import PydanticUndefined, to_jsonable_python

from identity_hub._space import SpaceBase
from identity_hub.domain.data import validate_json_payload, validate_model
from identity_hub.domain.field_changes import (
    NUMERIC_KINDS,
    FieldChange,
    decimal_add,
    field_change,
    numeric_value,
)
from identity_hub.domain.fields import DataNamespace, FieldInfo, check_namespace, field_annotation
from identity_hub.domain.idempotency import DATA_FAMILY, fingerprint
from identity_hub.domain.idempotency import namespace as key_namespace
from identity_hub.domain.payloads import model_from_payload, model_payload, payload_input
from identity_hub.errors import (
    ConcurrentModification,
    NotFound,
    OperationNotAllowed,
    ServiceTemplateUnavailable,
    ValidationFailed,
)
from identity_hub.service import Service
from identity_hub.store.base import DataRow, IdempotencyRequest, LeaseFence, StoreTx

__all__ = ["DataRecord", "IdentityDataMixin"]


@dataclass(frozen=True, slots=True)
class DataRecord[M: BaseModel]:
    value: M
    schema_version: int
    version: int  # передаётся в save(expected_version=...) для оптимистической блокировки
    updated_at: datetime


class IdentityDataMixin(SpaceBase):
    async def _load_data[M: BaseModel](
        self,
        identity_id: UUID,
        namespace: str,
        schema: type[M],
        *,
        schema_version: int | None = None,
        fence: LeaseFence | None = None,
    ) -> DataRecord[M] | None:
        """Прочитать неймспейс. Другая версия схемы — ValidationFailed (миграция — у пользователя)."""
        check_namespace(namespace)
        async with self._tx(own=fence is not None) as tx:
            if fence is not None:
                await tx.check_fence(fence, lock=False)
            identity = await self._identity(tx, identity_id)
            schema_version = await self._data_schema_version(
                identity.service, namespace, schema, schema_version
            )
            row = await tx.load_data(identity_id, namespace)
        return _data_record(namespace, schema, schema_version, row)

    async def _load_declared_data(
        self,
        identity_id: UUID,
        *,
        fence: LeaseFence | None = None,
    ) -> dict[str, DataRecord[BaseModel] | None]:
        """Прочитать значения всех неймспейсов, объявленных сервисом аккаунта."""
        async with self._tx(own=fence is not None) as tx:
            if fence is not None:
                await tx.check_fence(fence, lock=False)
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
        fence: LeaseFence | None = None,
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
            fence=fence,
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
        fence: LeaseFence | None = None,
    ) -> int:
        return await self._write_data(
            identity_id,
            namespace,
            changes,
            expected_version=expected_version,
            actor=actor,
            correction=correction,
            reason=reason,
            fence=fence,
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
        increment: bool = False,
        idempotency_key: str | None = None,
        fence: LeaseFence | None = None,
    ) -> int:
        check_namespace(namespace)
        if not actor.strip():
            raise ValidationFailed("actor: требуется имя автора")
        async with self._tx(own=fence is not None, checked=idempotency_key is None) as tx:
            replay: int | None = None
            if idempotency_key is not None:
                assert isinstance(value, Mapping)
                if not idempotency_key or len(idempotency_key) > 256:
                    raise ValidationFailed("idempotency_key: от 1 до 256 символов")
                scope = key_namespace(tx.space.id, DATA_FAMILY)
                claim = await tx.claim_idempotency_key(
                    IdempotencyRequest(
                        namespace=scope,
                        key=idempotency_key,
                        operation="increment",
                        fingerprint=fingerprint(
                            "increment",
                            {
                                "identity_id": identity_id,
                                "namespace": namespace,
                                "actor": actor,
                                "deltas": {name: _decimal_key(delta) for name, delta in value.items()},
                            },
                        ),
                        ttl=self.hub.retention.operation_keys,
                        owner_identity_id=identity_id,
                        allow_legacy=False,
                    )
                )
                await self._check_expected(tx)
                if not claim.claimed:
                    version = (claim.result or {}).get("version")
                    if (
                        claim.result_type != DATA_FAMILY
                        or claim.result_version != 1
                        or type(version) is not int
                    ):
                        raise ConcurrentModification("idempotency_key", "increment")
                    replay = version
            if fence is None:
                await tx.lock_identities([identity_id])
            else:
                await tx.check_fence(fence)
            if replay is not None:
                return replay
            identity = await self._identity(tx, identity_id)
            service = await self._data_service(identity.service)
            declared = _declaration(service, namespace)
            fields = (
                tuple(
                    field
                    for field in service.fields.values()
                    if field.source == "data" and field.namespace == namespace
                )
                if service is not None
                else ()
            )
            baselines: dict[str, Decimal] = {}
            row = await tx.lock_data(identity_id, namespace)
            current_version = row.version if row is not None else None
            replacing = isinstance(value, BaseModel)
            if not replacing and expected_version is not None and expected_version != current_version:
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
                if increment:
                    if row is None:
                        try:
                            raw = declared.model.model_construct().model_dump(round_trip=True)
                        except (KeyError, ValueError):
                            raise ValidationFailed(
                                f"increment: {namespace}: начальные значения неизвестны"
                            ) from None
                    value, baselines = _increment_patch(declared.model, fields, raw, value)
                merged = _merge_patch(declared.model, raw, value)
                model = validate_model(declared.model, merged, f"identity_data.{namespace}")

            data = model_payload(model)
            validate_json_payload(data, f"identity_data.{namespace}")
            if replacing and expected_version != current_version:
                raise ConcurrentModification("identity_data", f"{identity_id}/{namespace}", expected_version)
            for field in fields:
                if field.key in baselines and numeric_value(_at_path(data, field.path)) is None:
                    raise ValidationFailed(f"increment: {field.key}: результат неизвестен")
            historical = tuple(field for field in fields if field.history)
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
                    baselines=baselines,
                    lease_id=fence.lease_id if fence is not None else None,
                )
            version = await tx.save_data(identity_id, namespace, data, schema_version, current_version)
            if version is None:
                raise ConcurrentModification("identity_data", f"{identity_id}/{namespace}", expected_version)
            if changes:
                await tx.insert_field_changes(identity_id, identity.service, changes)
            if idempotency_key is not None:
                await tx.complete_idempotency_key(
                    key_namespace(tx.space.id, DATA_FAMILY),
                    idempotency_key,
                    "succeeded",
                    result_type=DATA_FAMILY,
                    result_version=1,
                    result={"version": version},
                )
            return version

    async def _increment_data(
        self,
        identity_id: UUID,
        namespace: str,
        deltas: Mapping[str, int | float | Decimal],
        *,
        actor: str,
        idempotency_key: str | None = None,
        fence: LeaseFence | None = None,
    ) -> int:
        if not deltas:
            raise ValidationFailed("increment: требуется хотя бы одно поле")
        values: dict[str, Decimal] = {}
        for name, delta in deltas.items():
            if not isinstance(delta, int | float | Decimal) or isinstance(delta, bool):
                raise ValidationFailed(f"increment: {name}: требуется число")
            number = numeric_value(delta)
            assert number is not None
            values[name] = number
        return await self._write_data(
            identity_id,
            namespace,
            values,
            expected_version=None,
            actor=actor,
            increment=True,
            idempotency_key=idempotency_key,
            fence=fence,
        )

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
        field = model.model_fields[name]
        annotation, _ = field_annotation(field.annotation)
        if isinstance(annotation, type) and issubclass(annotation, BaseModel) and isinstance(value, Mapping):
            previous = current.get(name)
            if previous is None:
                previous = _model_default(field, result)
                if isinstance(previous, BaseModel):
                    previous = previous.model_dump(round_trip=True)
            value = _merge_patch(annotation, previous if isinstance(previous, Mapping) else {}, value)
        result[name] = value
    return result


def _at_path(value: Any, path: tuple[str, ...]) -> Any:
    for name in path:
        if isinstance(value, BaseModel):
            value = getattr(value, name, None)
        elif isinstance(value, Mapping):
            value = value.get(name)
        else:
            return None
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
        default = _model_default(field, previous)
        if default is not PydanticUndefined and default is not None:
            return to_jsonable_python(_at_path(default, path[index + 1 :]))
        annotation, _ = field_annotation(field.annotation)
        if not isinstance(annotation, type) or not issubclass(annotation, BaseModel):
            return None
        model = annotation
        nested = previous.get(name)
        previous = nested if isinstance(nested, Mapping) else {}
    return None


def _model_default(field: ModelFieldInfo, previous: Mapping[str, Any]) -> Any:
    if field.default_factory is None:
        return field.default
    if getattr(field, "default_factory_takes_validated_data", False):
        return field.get_default(call_default_factory=True, validated_data=dict(previous))
    return field.get_default(call_default_factory=True)


def _decimal_key(value: Decimal) -> str:
    """Каноническая запись прибавки без округления и незначащих нулей."""
    if not value:
        return "0"
    sign, digits, exponent = value.as_tuple()
    coefficient = "".join(map(str, digits))
    trimmed = coefficient.rstrip("0")
    return f"{'-' if sign else ''}{trimmed}e{int(exponent) + len(coefficient) - len(trimmed)}"


def _increment_patch(
    model: type[BaseModel],
    fields: tuple[FieldInfo, ...],
    current: Mapping[str, Any],
    deltas: Mapping[str, Decimal],
) -> tuple[dict[str, Any], dict[str, Decimal]]:
    """Подготовить изменение по путям каталога и начальные остатки для журнала."""
    by_name = {".".join(field.path): field for field in fields if field.kind in NUMERIC_KINDS}
    patch: dict[str, Any] = {}
    baselines: dict[str, Decimal] = {}
    for name, delta in deltas.items():
        field = by_name.get(name)
        if field is None:
            raise ValidationFailed(f"increment: {name}: требуется объявленное числовое поле")
        before = _at_path(current, field.path)
        if before is None:
            before = _default_value(model, field.path, current)
        baseline = numeric_value(before)
        if baseline is None:
            raise ValidationFailed(f"increment: {name}: начальное значение неизвестно")
        baselines[field.key] = baseline
        new_value = decimal_add(baseline, delta)
        value: Decimal | int | float = new_value
        if field.kind == "integer" and new_value == new_value.to_integral_value():
            value = int(new_value)
        elif field.kind == "number":
            value = float(new_value)
        node = patch
        for part in field.path[:-1]:
            node = node.setdefault(part, {})
        node[field.path[-1]] = value
    return patch, baselines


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
    baselines: Mapping[str, Decimal],
    lease_id: UUID | None,
) -> list[FieldChange]:
    existing = await tx.fields_with_history(identity_id, [field.key for field in fields])
    changes = []
    for field in fields:
        before, after = _at_path(old, field.path), _at_path(new, field.path)
        has_history = field.key in existing
        if field.key in baselines:
            baseline = baselines[field.key]
            if not has_history or before is None:
                changes.append(
                    FieldChange(
                        field=field.key,
                        kind="initial",
                        new_num=baseline,
                        actor=actor,
                        lease_id=lease_id,
                    )
                )
            before = baseline
            has_history = True
        change = field_change(
            field,
            before,
            after,
            explicit=_explicit(explicit, field.path),
            has_history=has_history,
            default=(
                _default_value(model, field.path, old)
                if before is not None and after is not None and before != after and not has_history
                else None
            ),
            actor=actor,
            correction=correction,
            reason=reason,
            lease_id=lease_id,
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
