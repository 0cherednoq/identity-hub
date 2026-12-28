"""Проверка прав для ручек HTTP API."""

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from litestar import Request
from litestar.exceptions import NotAuthorizedException, PermissionDeniedException


@dataclass(frozen=True, slots=True)
class Principal:
    """Пользователь проекта и его доступ к API. None в spaces даёт доступ ко всем пространствам."""

    name: str
    permissions: frozenset[str] = frozenset({"read"})
    spaces: frozenset[str] | None = None


Auth = Callable[[Request[Any, Any, Any]], Principal | Awaitable[Principal | None] | None]


async def require_principal(
    auth: Auth, request: Request[Any, Any, Any], permission: str, *, space: str | None = None
) -> Principal:
    principal = auth(request)
    if inspect.isawaitable(principal):
        principal = await principal
    if principal is None:
        raise NotAuthorizedException()
    if permission not in principal.permissions:
        raise PermissionDeniedException()
    if space is not None and principal.spaces is not None and space not in principal.spaces:
        raise PermissionDeniedException()
    return principal
