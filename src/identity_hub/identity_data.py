"""Данные пользователя по неймспейсам (ТЗ FR-3.6).

Escape hatch для небольшого состояния домена (`farm.notcoin`). Библиотека хранит JSON,
версию схемы и версию записи для оптимистической блокировки; содержимое не интерпретирует.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from identity_hub._space import SpaceBase
from identity_hub.domain.data import validate_json_payload
from identity_hub.domain.fields import DataNamespace, check_namespace
from identity_hub.domain.payloads import model_from_payload, model_payload
from identity_hub.errors import (
    ConcurrentModification,
    NotFound,
    OperationNotAllowed,
    ServiceTemplateUnavailable,
    ValidationFailed,
)
from identity_hub.store.base import DataRow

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
    ) -> int:
        """Записать неймспейс. `expected_version=None` — создать; иначе — версия из `load_data`.

        Возвращает новую версию; параллельное изменение — ConcurrentModification.
        Выполняется в транзакции пользователя, если она передана (ТЗ §7.2).
        """
        check_namespace(namespace)
        async with self._tx() as tx:
            identity = await self._identity(tx, identity_id)
            schema_version = await self._data_schema_version(
                identity.service, namespace, type(value), schema_version
            )
            data = model_payload(value)
            validate_json_payload(data, f"identity_data.{namespace}")
            version = await tx.save_data(identity_id, namespace, data, schema_version, expected_version)
        if version is None:
            raise ConcurrentModification("identity_data", f"{identity_id}/{namespace}", expected_version)
        return version

    async def _data_schema_version(
        self, service: str, namespace: str, model: type[BaseModel], version: int | None
    ) -> int:
        try:
            declaration = (await self.hub.resolve_service(service)).data.get(namespace)
        except (NotFound, OperationNotAllowed, ServiceTemplateUnavailable):
            declaration = None
        if declaration is None:
            return 1 if version is None else version
        declared = declaration if isinstance(declaration, DataNamespace) else DataNamespace(declaration)
        if model is not declared.model:
            raise ValidationFailed(f"identity_data {namespace}: ожидалась модель {declared.model.__name__}")
        if version is not None and version != declared.version:
            raise ValidationFailed(f"identity_data {namespace}: ожидалась версия схемы {declared.version}")
        return declared.version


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
