"""Подготовка JSON-значений для хранения."""

from base64 import b64decode, b64encode
from collections.abc import Mapping, Sequence
from types import UnionType
from typing import Annotated, Any, Union, cast, get_args, get_origin

import pydantic_core
from pydantic import Base64Bytes, Base64UrlBytes, BaseModel, RootModel, SecretBytes, SecretStr
from pydantic.types import Base64Encoder, Base64UrlEncoder

from identity_hub.errors import ValidationFailed

MAX_SECRET_BYTES = 512 * 1024
_BINARY_KEY = "$identity_hub.base64"
_BASE64_METADATA = {
    get_args(Base64Bytes)[1]: Base64Encoder,
    get_args(Base64UrlBytes)[1]: Base64UrlEncoder,
}


def _encode_binary(value: Any) -> Any:
    if isinstance(value, bytes):
        return {_BINARY_KEY: b64encode(value).decode("ascii")}
    if isinstance(value, Mapping):
        return {k: _encode_binary(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_encode_binary(v) for v in value]
    return value


def _unwrap_binary(value: Any) -> bytes | None:
    if isinstance(value, dict) and len(value) == 1 and isinstance(encoded := value.get(_BINARY_KEY), str):
        try:
            decoded = b64decode(encoded, validate=True)
            if b64encode(decoded).decode("ascii") == encoded:
                return decoded
        except ValueError:
            pass
    return None


def restore_binary(value: Any) -> Any:
    """Восстановить двоичные значения в JSON-документе."""
    if isinstance(value, dict):
        if (decoded := _unwrap_binary(value)) is not None:
            return decoded
        return {k: restore_binary(v) for k, v in value.items()}
    if isinstance(value, list):
        return [restore_binary(v) for v in value]
    return value


def _stored_base64(value: Any, annotation: Any, *, reading: bool) -> Any:
    """Согласовать форму Base64Bytes у Pydantic с сырыми байтами в JSON-обёртке."""
    origin = get_origin(annotation)
    if origin is Annotated:
        annotation, *metadata = get_args(annotation)
        for marker, encoder in _BASE64_METADATA.items():
            if marker in metadata:
                if reading and (raw := _unwrap_binary(value)) is not None:
                    return encoder.encode(raw)
                if not reading and isinstance(value, bytes):
                    return encoder.decode(value)
                return value
        origin = get_origin(annotation)

    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if issubclass(annotation, RootModel):
            return _stored_base64(
                value, annotation.model_fields["root"].rebuild_annotation(), reading=reading
            )
        if isinstance(value, Mapping):
            fields = annotation.model_fields
            return {
                key: _stored_base64(item, fields[key].rebuild_annotation(), reading=reading)
                if key in fields
                else item
                for key, item in value.items()
            }
    args = get_args(annotation)
    if origin in (UnionType, Union):
        for variant in args:
            converted = _stored_base64(value, variant, reading=reading)
            if converted != value:
                return converted
    if args and isinstance(value, Mapping) and origin in (dict, Mapping):
        return {key: _stored_base64(item, args[1], reading=reading) for key, item in value.items()}
    if (
        args
        and isinstance(value, list | tuple | set | frozenset)
        and origin in (list, tuple, set, frozenset, Sequence)
    ):
        if origin is tuple and args[-1] is not Ellipsis:
            return [
                _stored_base64(item, args[index], reading=reading) if index < len(args) else item
                for index, item in enumerate(value)
            ]
        return [_stored_base64(item, args[0], reading=reading) for item in value]
    return value


def _dump_model(value: BaseModel, *, exclude_none: bool = False) -> Any:
    data = value.model_dump(mode="python", round_trip=True, exclude_none=exclude_none)
    return _stored_base64(data, type(value), reading=False)


def model_payload(value: BaseModel, *, exclude_none: bool = False) -> dict[str, Any]:
    """Сериализовать открытую модель в хранимый JSON с масками секретов."""
    data = _dump_model(value, exclude_none=exclude_none)
    return cast(dict[str, Any], pydantic_core.to_jsonable_python(_encode_binary(data)))


def payload_input(model: type[BaseModel], value: Mapping[str, Any]) -> dict[str, Any]:
    """Хранимый JSON модели в виде, который принимает её проверка."""
    return cast(dict[str, Any], restore_binary(_stored_base64(dict(value), model, reading=True)))


def model_from_payload[M: BaseModel](model: type[M], value: Mapping[str, Any]) -> M:
    """Прочитать модель из формата хранения."""
    return model.model_validate(payload_input(model, value))


def reveal(value: Any) -> Any:
    """Рекурсивно получить значения полей, включая SecretStr и SecretBytes."""
    if isinstance(value, SecretStr | SecretBytes):
        return value.get_secret_value()
    if isinstance(value, BaseModel):
        if isinstance(value, RootModel):
            return reveal(value.root)
        return {name: reveal(getattr(value, name)) for name in type(value).model_fields}
    if isinstance(value, Mapping):
        return {k: reveal(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [reveal(v) for v in value]
    return value


def json_value(value: Any, *, input_model: type[BaseModel] | None = None) -> Any:
    """Получить JSON, используя схему для двоичных полей во входном словаре."""
    if input_model is not None and isinstance(value, Mapping):
        value = _stored_base64(value, input_model, reading=False)
    return pydantic_core.to_jsonable_python(_secret_payload(value))


def _secret_payload(value: Any) -> Any:
    data = _dump_model(value) if isinstance(value, BaseModel) else value
    return _encode_binary(reveal(data))


def payload_dict(value: Any) -> dict[str, Any]:
    """Получить JSON-объект, проверив размер сериализованной записи."""
    data = pydantic_core.to_json(_secret_payload(value))
    if len(data) > MAX_SECRET_BYTES:
        raise ValidationFailed(f"секрет больше {MAX_SECRET_BYTES // 1024} KiB")
    obj = pydantic_core.from_json(data)
    if not isinstance(obj, dict):
        raise ValidationFailed("секрет должен быть JSON-объектом")
    return obj
