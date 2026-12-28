"""Маленькие файлы MMDB для тестов базы стран.

Файл собирается в тесте библиотекой `mmdb-writer` (тестовая зависимость), настоящая база DB-IP
не скачивается. Записи повторяют формат DB-IP Lite: `{"country": {"iso_code": "DE"}}`.
"""

from __future__ import annotations

import gzip
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mmdb_writer import MMDBWriter
from netaddr import IPSet

# Сети с известными адресами из проверки файла и две сети для массовых проверок.
NETWORKS: dict[str, str] = {
    "8.8.8.0/24": "US",
    "1.1.1.0/24": "AU",
    "9.9.9.0/24": "CH",
    "2001:4860::/32": "US",
    "5.0.0.0/8": "DE",
    "31.0.0.0/8": "PL",
    "2a02::/16": "DE",
}


class _Writer(MMDBWriter):  # type: ignore[misc]
    def __init__(self, built_at: datetime, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.built_at = built_at

    def _build_meta(self) -> dict[str, Any]:
        return super()._build_meta() | {"build_epoch": int(self.built_at.timestamp())}


def build_mmdb(
    networks: Mapping[str, str | dict[str, Any]] = NETWORKS,
    *,
    database_type: str = "DBIP-Country-Lite",
    built_at: datetime | None = None,
    ip_version: int = 6,
    compress: bool = False,
) -> bytes:
    """Байты файла MMDB: сеть → код страны (или произвольная запись)."""
    writer = _Writer(
        built_at or datetime.now(UTC),
        ip_version=ip_version,
        ipv4_compatible=ip_version == 6,
        database_type=database_type,
    )
    for network, record in networks.items():
        content = {"country": {"iso_code": record}} if isinstance(record, str) else record
        writer.insert_network(IPSet([network]), content)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "test.mmdb"
        writer.to_db_file(str(path))
        data = path.read_bytes()
    return gzip.compress(data) if compress else data
