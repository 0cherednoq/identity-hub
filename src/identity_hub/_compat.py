"""Временные формы вызовов для перехода на 2.0."""

from __future__ import annotations

import warnings
from collections.abc import Mapping
from pathlib import Path


class SecretValue(str):
    """Строковое значение с прежним методом reveal()."""

    def reveal(self) -> str:
        return str(self)


class StaticSecretsProvider:
    """Устаревший параметр конфигурации."""

    def __init__(
        self,
        keys: Mapping[str, bytes],
        active: str,
        *,
        fingerprint_keys: Mapping[str, bytes] | None = None,
        fingerprint_active: str | None = None,
    ) -> None:
        warnings.warn(
            "StaticSecretsProvider устарел; удалите провайдер ключей", DeprecationWarning, stacklevel=2
        )


class EnvSecretsProvider(StaticSecretsProvider):
    """Устаревшая конфигурация ключей из окружения."""

    def __init__(
        self,
        variable: str = "IDENTITY_HUB_KEK",
        fingerprint_variable: str = "IDENTITY_HUB_FINGERPRINT_KEYS",
    ) -> None:
        warnings.warn(
            "EnvSecretsProvider устарел; удалите провайдер ключей", DeprecationWarning, stacklevel=2
        )


class FileSecretsProvider(StaticSecretsProvider):
    """Устаревшая конфигурация ключей из файла."""

    def __init__(self, path: str | Path, *, fingerprint_path: str | Path | None = None) -> None:
        warnings.warn(
            "FileSecretsProvider устарел; удалите провайдер ключей", DeprecationWarning, stacklevel=2
        )
