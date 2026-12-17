"""Чтение каталога полей сервиса."""

from identity_hub.api._base import Namespace
from identity_hub.domain.fields import FieldCatalog

__all__ = ["Fields"]


class Fields(Namespace):
    """Каталог полей: `space.fields`."""

    __slots__ = ()

    async def catalog(self, service: str) -> FieldCatalog:
        """Вернуть каталог текущего объявления сервиса."""
        return (await self._space.hub.resolve_service(service)).fields
