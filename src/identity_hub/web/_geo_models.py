"""Модели HTTP-раздела базы стран."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from litestar.datastructures import UploadFile

from identity_hub.api.proxies import ProxyCreate, ProxyCreated, ProxyCreateManyResult
from identity_hub.errors import ValidationFailed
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
    source: GeoSource = field(default_factory=GeoSource)

    @classmethod
    def from_info(cls, info: GeoInfo | None) -> GeoInfoResponse:
        if info is None:
            return cls(False, False, None, None, None, None, False)
        return cls(True, info.available, info.name, info.built_at, info.updated_at, info.size, info.stale)


@dataclass(slots=True)
class GeoUpload:
    file: UploadFile


@dataclass(slots=True)
class GeoProxyItem:
    """Строка списка: URL прокси, необязательные тип и страна (её человек задал или видел)."""

    url: str
    kind: str | None = None
    country: str | None = None
    country_source: str | None = None

    def to_item(self) -> str | ProxyCreate:
        if self.kind is None and self.country is None and self.country_source is None:
            return self.url
        try:
            return ProxyCreate.from_url(
                self.url, kind=self.kind, country=self.country, country_source=self.country_source
            )
        except ValidationFailed:
            # Ошибку разбора покажет проверка списка в своей строке.
            return self.url


@dataclass(slots=True)
class GeoProxyListRequest:
    group: str
    items: list[GeoProxyItem]
    max_identities: int | None = 3

    def to_items(self) -> list[str | ProxyCreate]:
        return [item.to_item() for item in self.items]


@dataclass(frozen=True, slots=True)
class GeoProxyImportResponse:
    created: int
    updated: int
    skipped: int
    items: list[ProxyCreated]

    @classmethod
    def from_result(cls, result: ProxyCreateManyResult) -> GeoProxyImportResponse:
        return cls(len(result.created), len(result.updated), len(result.skipped), result.items)
