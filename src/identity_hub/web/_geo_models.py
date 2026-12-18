"""Модели HTTP-раздела базы стран."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from litestar.datastructures import UploadFile

from identity_hub.geo import DBIP_LICENSE, DBIP_LICENSE_URL, DBIP_PAGE, GeoInfo


@dataclass(frozen=True, slots=True)
class GeoSource:
    """Откуда данные: ссылку на DB-IP требует лицензия CC BY 4.0."""

    name: str = "DB-IP Lite"
    url: str = DBIP_PAGE
    license: str = DBIP_LICENSE
    license_url: str = DBIP_LICENSE_URL


@dataclass(frozen=True, slots=True)
class GeoInfoResponse:
    configured: bool
    available: bool
    name: str | None
    built_at: datetime | None
    updated_at: datetime | None
    size: int | None
    stale: bool
    fetching: bool
    last_error: str | None
    last_attempt_at: datetime | None
    source: GeoSource = field(default_factory=GeoSource)

    @classmethod
    def from_info(cls, info: GeoInfo | None) -> GeoInfoResponse:
        if info is None:
            return cls(False, False, None, None, None, None, False, False, None, None)
        return cls(
            True,
            info.available,
            info.name,
            info.built_at,
            info.updated_at,
            info.size,
            info.stale,
            info.fetching,
            info.last_error,
            info.last_attempt_at,
        )


@dataclass(slots=True)
class GeoUpload:
    file: UploadFile
