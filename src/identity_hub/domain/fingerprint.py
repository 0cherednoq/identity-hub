"""Канонические отпечатки значений."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from identity_hub.domain.payloads import json_value


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def fingerprint_value(scheme: str, host: str, port: int, username: str | None) -> str:
    """Каноническое значение для поиска дублей прокси."""
    return f"proxy:v1|{scheme}|{host.lower()}|{port}|{username or ''}"


def value_fingerprint(value: BaseModel | Mapping[str, Any]) -> str:
    """Отпечаток канонического JSON записи credentials или сессии."""
    return sha256(json.dumps(json_value(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")))
