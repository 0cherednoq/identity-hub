"""`space.data` — версионируемые данные приложения по неймспейсам identity (IMP-23).

Данные хранятся открытым JSON: прогресс прогрева, курсоры, счётчики. Не для секретов.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from identity_hub.api._base import Namespace
from identity_hub.identity_data import DataRecord

__all__ = ["IdentityData"]


class IdentityData(Namespace):
    """Данные приложения: `space.data`."""

    __slots__ = ()

    async def load[M: BaseModel](
        self, identity_id: UUID, namespace: str, schema: type[M], *, schema_version: int | None = None
    ) -> DataRecord[M] | None:
        """Прочитать неймспейс (`farm.warmup`); `None` — записи нет.

        Другая `schema_version` — `ValidationFailed`: миграция данных на стороне приложения.
        """
        return await self._space._load_data(identity_id, namespace, schema, schema_version=schema_version)

    async def load_declared(self, identity_id: UUID) -> dict[str, DataRecord[BaseModel] | None]:
        """Прочитать все объявленные неймспейсы; отсутствующая запись представлена `None`."""
        return await self._space._load_declared_data(identity_id)

    async def save(
        self,
        identity_id: UUID,
        namespace: str,
        value: BaseModel,
        *,
        expected_version: int | None,
        schema_version: int | None = None,
        actor: str = "system",
    ) -> int:
        """Записать неймспейс и вернуть новую версию.

        `expected_version=None` — создать; иначе версия из `load`. Устаревшая версия —
        `ConcurrentModification`.
        """
        return await self._space._save_data(
            identity_id,
            namespace,
            value,
            expected_version=expected_version,
            schema_version=schema_version,
            actor=actor,
        )

    async def patch(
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
        """Изменить переданные поля объявленного документа и вернуть новую версию."""
        return await self._space._patch_data(
            identity_id,
            namespace,
            changes,
            actor=actor,
            expected_version=expected_version,
            correction=correction,
            reason=reason,
        )

    async def increment(
        self,
        identity_id: UUID,
        namespace: str,
        deltas: Mapping[str, int | float | Decimal],
        *,
        actor: str,
        idempotency_key: str | None = None,
    ) -> int:
        """Прибавить числа к полям объявленного документа и вернуть новую версию."""
        return await self._space._increment_data(
            identity_id, namespace, deltas, actor=actor, idempotency_key=idempotency_key
        )
