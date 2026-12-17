"""Ошибки HTTP API и их сериализация."""

import logging
from dataclasses import dataclass
from typing import Any

from litestar import Request, Response
from litestar.exceptions import HTTPException

from identity_hub.errors import (
    AlreadyExists,
    ConcurrentModification,
    IdempotencyConflict,
    NotFound,
    OperationNotAllowed,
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
)
_HTTP_ERRORS = {
    400: ("bad_request", "Некорректный запрос"),
    401: ("unauthorized", "Требуется вход"),
    403: ("forbidden", "Доступ запрещён"),
    404: ("not_found", "Ручка не найдена"),
    405: ("method_not_allowed", "Метод не разрешён"),
}


@dataclass(frozen=True, slots=True)
class ErrorBody:
    code: str
    message: str
    details: list[Any]


@dataclass(frozen=True, slots=True)
class ErrorResponse:
    error: ErrorBody


def error_response(_request: Request[Any, Any, Any], exc: Exception) -> Response[ErrorResponse]:
    if isinstance(exc, NotFound):
        return Response(ErrorResponse(ErrorBody(exc.code, str(exc), [])), status_code=404)
    if isinstance(exc, ValidationFailed):
        details = exc.context["errors"]
        return Response(ErrorResponse(ErrorBody(exc.code, str(exc), details)), status_code=422)
    if isinstance(exc, _CONFLICTS):
        return Response(ErrorResponse(ErrorBody(exc.code, str(exc), [])), status_code=409)
    if isinstance(exc, HTTPException) and 400 <= exc.status_code < 500:
        code, message = _HTTP_ERRORS.get(exc.status_code, ("bad_request", "Некорректный запрос"))
        return Response(
            ErrorResponse(ErrorBody(code, message, [])),
            status_code=exc.status_code,
            headers=exc.headers,
        )
    _logger.error("Необработанная ошибка HTTP API Identity Hub", exc_info=exc)
    return Response(
        ErrorResponse(ErrorBody("internal", "Внутренняя ошибка", [])),
        status_code=500,
    )
