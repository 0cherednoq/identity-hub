"""Подготовка JSON-значений для хранения."""

from collections.abc import Mapping
from typing import Any, cast

import pydantic_core
from pydantic import BaseModel, SecretBytes, SecretStr

from identity_hub.errors import ValidationFailed

MAX_SECRET_BYTES = 512 * 1024


def reveal(value: Any) -> Any:
    """Рекурсивно получить значения полей, включая SecretStr и SecretBytes."""
    if isinstance(value, SecretStr | SecretBytes):
        return value.get_secret_value()
    if isinstance(value, BaseModel):
        if getattr(type(value), "__pydantic_root_model__", False):
            return reveal(cast(Any, value).root)
        return {name: reveal(getattr(value, name)) for name in type(value).model_fields}
    if isinstance(value, Mapping):
        return {k: reveal(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [reveal(v) for v in value]
    return value


def json_value(value: Any) -> Any:
    return pydantic_core.to_jsonable_python(reveal(value))


def payload_dict(value: Any) -> dict[str, Any]:
    """Получить JSON-объект, проверив размер сериализованной записи."""
    data = pydantic_core.to_json(reveal(value))
    if len(data) > MAX_SECRET_BYTES:
        raise ValidationFailed(f"секрет больше {MAX_SECRET_BYTES // 1024} KiB")
    obj = pydantic_core.from_json(data)
    if not isinstance(obj, dict):
        raise ValidationFailed("секрет должен быть JSON-объектом")
    return obj
