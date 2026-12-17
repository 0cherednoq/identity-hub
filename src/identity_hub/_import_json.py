"""JSON-представление полей импорта с сохранением двоичных значений."""

from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from collections.abc import Mapping
from typing import Any

import pydantic_core
from pydantic import BaseModel, SecretBytes, SecretStr

from identity_hub.errors import ValidationFailed


def encode_value(value: Any) -> Any:
    if isinstance(value, BaseModel):
        # Для полей Base64Bytes схема на входе ждёт кодированное значение.
        value = value.model_dump(round_trip=True, by_alias=True)
    if isinstance(value, SecretBytes | SecretStr):
        value = value.get_secret_value()
    if isinstance(value, bytes):
        return {"$bytes": b64encode(value).decode("ascii")}
    if isinstance(value, Mapping):
        encoded = {key: encode_value(item) for key, item in value.items()}
        if encoded.keys() in ({"$bytes"}, {"$object"}):
            return {"$object": encoded}
        return encoded
    if isinstance(value, list | tuple | set | frozenset):
        return [encode_value(item) for item in value]
    return pydantic_core.to_jsonable_python(value)


def decode_value(value: Any) -> Any:
    if isinstance(value, dict):
        if value.keys() == {"$bytes"}:
            encoded = value["$bytes"]
            if isinstance(encoded, str):
                try:
                    return b64decode(encoded, validate=True)
                except (Base64Error, ValueError):
                    pass
            raise ValidationFailed("Двоичное значение должно содержать корректный base64")
        if value.keys() == {"$object"}:
            value = value["$object"]
            if not isinstance(value, dict):
                raise ValidationFailed("Значение $object должно быть объектом JSON")
        return {key: decode_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [decode_value(item) for item in value]
    return value
