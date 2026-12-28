"""`space.data` — версионируемые данные приложения по неймспейсам identity (IMP-23).

Данные хранятся открытым JSON: прогресс прогрева, курсоры, счётчики. Не для секретов.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from pydantic import BaseModel

from identity_hub.api._base import Namespace
from identity_hub.identity_data import DataRecord

if TYPE_CHECKING:
    from identity_hub.hub import SpaceHandle
    from identity_hub.lease import Lease

__all__ = ["IdentityData", "LeaseData"]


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


class LeaseData(Namespace):
    """Данные аккаунта под полным fence аренды."""

    __slots__ = ("_lease",)

    def __init__(self, lease: Lease[Any, Any]) -> None:
        super().__init__(cast("SpaceHandle", lease.pool.space))
        self._lease = lease

    async def load[M: BaseModel](
        self, namespace: str, schema: type[M], *, schema_version: int | None = None
    ) -> DataRecord[M] | None:
        """Прочитать документ текущего аккаунта."""
        lease = self._lease
        lease.check()
        return await self._space._load_data(
            lease.identity_id,
            namespace,
            schema,
            schema_version=schema_version,
            fence=lease.fence,
        )

    async def load_declared(self) -> dict[str, DataRecord[BaseModel] | None]:
        """Прочитать объявленные документы текущего аккаунта."""
        lease = self._lease
        lease.check()
        return await self._space._load_declared_data(lease.identity_id, fence=lease.fence)

    async def save(
        self,
        namespace: str,
        value: BaseModel,
        *,
        expected_version: int | None,
        schema_version: int | None = None,
        actor: str | None = None,
    ) -> int:
        """Заменить документ текущего аккаунта с проверкой версии и владения."""
        lease = self._lease
        lease.check()
        return await self._space._save_data(
            lease.identity_id,
            namespace,
            value,
            expected_version=expected_version,
            schema_version=schema_version,
            actor=lease.holder if actor is None else actor,
            fence=lease.fence,
        )

    async def patch(
        self,
        namespace: str,
        changes: Mapping[str, Any],
        *,
        actor: str | None = None,
        expected_version: int | None = None,
        correction: bool = False,
        reason: str | None = None,
    ) -> int:
        """Изменить переданные поля под арендой."""
        lease = self._lease
        lease.check()
        return await self._space._patch_data(
            lease.identity_id,
            namespace,
            changes,
            actor=lease.holder if actor is None else actor,
            expected_version=expected_version,
            correction=correction,
            reason=reason,
            fence=lease.fence,
        )

    async def increment(
        self,
        namespace: str,
        deltas: Mapping[str, int | float | Decimal],
        *,
        actor: str | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        """Прибавить числа к полям под арендой."""
        lease = self._lease
        lease.check()
        return await self._space._increment_data(
            lease.identity_id,
            namespace,
            deltas,
            actor=lease.holder if actor is None else actor,
            idempotency_key=idempotency_key,
            fence=lease.fence,
        )
