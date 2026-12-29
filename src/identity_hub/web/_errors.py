"""Ошибки HTTP API и их сериализация."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from litestar import MediaType, Request, Response
from litestar.exceptions import HTTPException, ValidationException
from litestar.openapi.datastructures import ResponseSpec

from identity_hub.errors import (
    AlreadyExists,
    ConcurrentModification,
    IdempotencyConflict,
    LeaseUnavailable,
    NotFound,
    OperationNotAllowed,
    ProxyAssignmentConflict,
    TransitionNotAllowed,
    ValidationFailed,
)

_logger = logging.getLogger(__name__)

_CONFLICTS = (
    AlreadyExists,
    ConcurrentModification,
    IdempotencyConflict,
    OperationNotAllowed,
    TransitionNotAllowed,
    # Админ назначает прокси: нет места на нём или пара изменилась параллельно.
    LeaseUnavailable,
    ProxyAssignmentConflict,
)
_HTTP_ERRORS = {
    400: ("bad_request", "Некорректный запрос"),
    401: ("unauthorized", "Требуется вход"),
    403: ("forbidden", "Доступ запрещён"),
    404: ("not_found", "Ручка не найдена"),
    405: ("method_not_allowed", "Метод не разрешён"),
    413: ("payload_too_large", "Тело запроса превышает допустимый размер"),
}


class HttpConflict(Exception):
    """Отказ HTTP-слоя со своим кодом ответа 409, например `proxy_checker_not_configured`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ErrorBody:
    code: str
    message: str
    details: list[Any]


@dataclass(frozen=True, slots=True)
class ErrorResponse:
    error: ErrorBody


def _error(
    status: int,
    code: str,
    message: str,
    *,
    details: list[Any] | None = None,
    headers: Mapping[str, str] | None = None,
) -> Response[ErrorResponse]:
    return Response(
        ErrorResponse(ErrorBody(code, message, details or [])),
        status_code=status,
        headers=headers,
        media_type=MediaType.JSON,
    )


def error_specs(*statuses: int) -> dict[int, ResponseSpec]:
    descriptions = {
        400: "Некорректный запрос",
        401: "Требуется вход",
        403: "Доступ запрещён",
        404: "Объект не найден",
        409: "Конфликт",
        413: "Тело запроса превышает допустимый размер",
        422: "Ошибка проверки данных",
        500: "Внутренняя ошибка",
        502: "Внешний источник недоступен",
        503: "Хранилище отчётов недоступно",
    }
    return {status: ResponseSpec(ErrorResponse, description=descriptions[status]) for status in statuses}


def schema_response(response: Response[Any]) -> Response[Any]:
    """Для неизвестного адреса внутри /schema используется общий ответ API."""
    if response.status_code == 404:
        code, message = _HTTP_ERRORS[404]
        return _error(404, code, message)
    return response


def validation_response(
    _request: Request[Any, Any, Any], _exc: ValidationException
) -> Response[ErrorResponse]:
    """Отказ при проверке типизированного тела запроса аккаунта."""
    return _error(422, "validation_error", "Неверные параметры запроса")


def error_response(_request: Request[Any, Any, Any], exc: Exception) -> Response[ErrorResponse]:
    if isinstance(exc, NotFound):
        return _error(404, exc.code, str(exc))
    if isinstance(exc, ValidationFailed):
        return _error(422, exc.code, str(exc), details=exc.context["errors"])
    if isinstance(exc, (*_CONFLICTS, HttpConflict)):
        return _error(409, exc.code, str(exc))
    if isinstance(exc, HTTPException) and exc.status_code == 503 and exc.detail == "analytics_unavailable":
        return _error(503, "analytics_unavailable", "Хранилище отчётов недоступно")
    if isinstance(exc, HTTPException) and 400 <= exc.status_code < 500:
        code, message = _HTTP_ERRORS.get(exc.status_code, ("bad_request", "Некорректный запрос"))
        return _error(exc.status_code, code, message, headers=exc.headers)
    _logger.error("Необработанная ошибка HTTP API Identity Hub", exc_info=exc)
    return _error(500, "internal", "Внутренняя ошибка")
