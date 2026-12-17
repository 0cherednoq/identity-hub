"""Подготовка JSON-значений для хранения."""

from base64 import b64decode, b64encode
from collections.abc import Mapping
from functools import lru_cache
from inspect import signature
from typing import Any, cast

import pydantic_core
from pydantic import BaseModel, SecretBytes, SecretStr
from pydantic.types import EncodedBytes
from pydantic_core import CoreSchema, SchemaSerializer, SchemaValidator, core_schema

from identity_hub.errors import ValidationFailed

MAX_SECRET_BYTES = 512 * 1024
_BINARY_KEY = "$identity_hub.base64"
# Готовые кодеки вложенных моделей не знают формата хранения.
_CODEC_OPTIONS: dict[str, Any] = (
    {"_use_prebuilt": False} if "_use_prebuilt" in signature(SchemaSerializer).parameters else {}
)


class _StoredBytes(bytes):
    """Байты, уже декодированные из формата хранения."""


def _binary_json(value: bytes) -> dict[str, str]:
    if not isinstance(value, bytes):
        raise pydantic_core.PydanticSerializationUnexpectedValue()
    return {_BINARY_KEY: b64encode(value).decode("ascii")}


def _encode_binary(value: Any) -> Any:
    if isinstance(value, bytes):
        return _binary_json(value)
    if isinstance(value, Mapping):
        return {k: _encode_binary(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_encode_binary(v) for v in value]
    return value


def restore_binary(value: Any) -> Any:
    """Восстановить двоичные значения в JSON-документе."""
    return _restore_binary(value, bytes)


def _restore_binary(value: Any, byte_type: type[bytes]) -> Any:
    if isinstance(value, dict):
        if len(value) == 1 and isinstance(encoded := value.get(_BINARY_KEY), str):
            try:
                decoded = b64decode(encoded, validate=True)
                if b64encode(decoded).decode("ascii") == encoded:
                    return byte_type(decoded)
            except ValueError:
                pass
        return {k: _restore_binary(v, byte_type) for k, v in value.items()}
    if isinstance(value, list):
        return [_restore_binary(v, byte_type) for v in value]
    return value


def _storage_schema(value: Any) -> Any:
    """Подставить кодек байтов, сохранив объявления полей и вложенные схемы."""
    if isinstance(value, list):
        return [_storage_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    # Метаданные Pydantic и пользовательские значения по умолчанию не являются схемами.
    schema = {
        key: item if key in {"metadata", "default", "config", "serialization"} else _storage_schema(item)
        for key, item in value.items()
    }
    if value.get("type") == "bytes" and "serialization" not in value:
        schema["serialization"] = core_schema.plain_serializer_function_ser_schema(
            _binary_json, when_used="json"
        )
    if value.get("type") == "function-after":
        function = value["function"]["function"]
        encoder = getattr(function, "__self__", None)
        if isinstance(encoder, EncodedBytes):

            def decode(data: bytes, handler: core_schema.ValidatorFunctionWrapHandler) -> Any:
                # EncodedBytes ожидает на входе кодированное значение, даже в режиме Python.
                return handler(encoder.encoder.encode(data) if isinstance(data, _StoredBytes) else data)

            schema["serialization"] = core_schema.plain_serializer_function_ser_schema(
                _binary_json, when_used="json"
            )
            return core_schema.no_info_wrap_validator_function(decode, schema)
    return schema


@lru_cache(maxsize=128)
def _storage_codec(model: type[BaseModel]) -> tuple[SchemaSerializer, SchemaValidator]:
    model.model_rebuild()
    schema: CoreSchema = _storage_schema(model.__pydantic_core_schema__)
    return SchemaSerializer(schema, **_CODEC_OPTIONS), SchemaValidator(schema, **_CODEC_OPTIONS)


def model_payload(value: BaseModel, *, exclude_none: bool = False) -> dict[str, Any]:
    """Сериализовать открытую модель, сохранив правила Pydantic для остальных полей."""
    serializer, _ = _storage_codec(type(value))
    return cast(dict[str, Any], serializer.to_python(value, mode="json", exclude_none=exclude_none))


def model_from_payload[M: BaseModel](model: type[M], value: Mapping[str, Any]) -> M:
    """Прочитать модель из формата хранения."""
    _, validator = _storage_codec(model)
    return cast(M, validator.validate_python(_restore_binary(dict(value), _StoredBytes)))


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
    return pydantic_core.to_jsonable_python(_encode_binary(reveal(value)))


def payload_dict(value: Any) -> dict[str, Any]:
    """Получить JSON-объект, проверив размер сериализованной записи."""
    data = pydantic_core.to_json(_encode_binary(reveal(value)))
    if len(data) > MAX_SECRET_BYTES:
        raise ValidationFailed(f"секрет больше {MAX_SECRET_BYTES // 1024} KiB")
    obj = pydantic_core.from_json(data)
    if not isinstance(obj, dict):
        raise ValidationFailed("секрет должен быть JSON-объектом")
    return obj
