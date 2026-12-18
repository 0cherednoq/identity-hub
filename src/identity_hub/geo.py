"""Страна прокси по скачанной базе IP (`identity-hub[geo]`).

Модуль живёт вне ядра: ядро не импортирует ни его, ни `maxminddb`. Страна определяется по
файлу MMDB без запросов в сеть. Файл один на машину: в кеше пользователя или в каталоге из
`IDENTITY_HUB_GEO_DIR`. В сеть ходят только `GeoDatabase.download` и `GeoDatabase.ensure`
(если файла нет), и только за самой базой DB-IP Lite: адреса прокси никуда не отправляются.

Данные DB-IP Lite распространяются по лицензии CC BY 4.0, рядом со страной нужна ссылка на
https://db-ip.com.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import ipaddress
import logging
import os
import sys
import threading
import urllib.request
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID, uuid4

from identity_hub.api.proxies import ProxyCreate
from identity_hub.errors import NotFound, ValidationFailed
from identity_hub.proxies import parse_proxy_url
from identity_hub.proxy_metadata import normalize_country

if TYPE_CHECKING:
    from maxminddb import Reader

    from identity_hub.hub import SpaceHandle

__all__ = [
    "DBIP_LICENSE",
    "DBIP_LICENSE_URL",
    "DBIP_PAGE",
    "DBIP_URL",
    "GEO_DIR_ENV",
    "CountryAssignment",
    "CountryLookup",
    "Fetch",
    "GeoDatabase",
    "GeoDownloadFailed",
    "GeoInfo",
    "assign_countries",
    "default_directory",
    "proxy_countries",
    "with_countries",
]

_logger = logging.getLogger(__name__)

DATABASE_FILE = "country.mmdb"
LOCK_FILE = ".country.mmdb.lock"
GEO_DIR_ENV = "IDENTITY_HUB_GEO_DIR"
DBIP_URL = "https://download.db-ip.com/free/dbip-country-lite-{month}.mmdb.gz"
DBIP_PAGE = "https://db-ip.com/db/download/ip-to-country-lite"
DBIP_LICENSE = "CC BY 4.0"
DBIP_LICENSE_URL = "https://creativecommons.org/licenses/by/4.0/"
STALE_AFTER = timedelta(days=60)
RETRY_AFTER = timedelta(hours=1)  # неудачное автоскачивание повторяется не чаще
LOCK_POLL = 0.05  # пауза между попытками взять занятую блокировку, секунды
MAX_DATABASE_BYTES = 256 * 1024 * 1024
# Адреса, которые есть в любой базе стран: по ним видно, что файл вообще про страны.
KNOWN_ADDRESSES = ("8.8.8.8", "1.1.1.1", "9.9.9.9", "2001:4860:4860::8888")

type Fetch = Callable[[str], Awaitable[bytes]]


class CountryLookup(Protocol):
    """Адрес → код страны ISO 3166-1 alpha-2 или `None`."""

    def country(self, address: str) -> str | None: ...


class GeoDownloadFailed(Exception):
    """Базу не удалось скачать или проверить. Прежний файл не тронут."""


@dataclass(frozen=True, slots=True)
class GeoInfo:
    """Сведения о файле базы. `available=False`: файла нет или он не читается.

    `fetching`, `last_error`, `last_attempt_at` — автоскачивание `ensure` в этом процессе:
    идёт ли оно сейчас, текст последней неудачи (после удачи `None`) и время последней попытки.
    """

    available: bool
    name: str | None = None
    built_at: datetime | None = None
    updated_at: datetime | None = None
    size: int | None = None
    stale: bool = False
    fetching: bool = False
    last_error: str | None = None
    last_attempt_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CountryAssignment:
    """Итог `assign_countries`: просмотрено прокси, записана страна, страна не определена."""

    checked: int
    updated: int
    unknown: int


@dataclass(frozen=True, slots=True)
class _Loaded:
    key: tuple[int, int, int] | None
    reader: Reader | None
    info: GeoInfo


INSTALL_HINT = 'Для базы стран установите identity-hub[geo]: pip install "identity-hub[geo]"'


def _maxminddb() -> Any:
    try:
        import maxminddb
    except ImportError:
        raise ImportError(INSTALL_HINT) from None
    return maxminddb


def default_directory() -> Path:
    """Каталог базы по умолчанию: `IDENTITY_HUB_GEO_DIR` или кеш пользователя (`.../identity-hub/geo`)."""
    if configured := os.environ.get(GEO_DIR_ENV):
        return Path(configured)
    try:
        import platformdirs
    except ImportError:
        raise ImportError(INSTALL_HINT) from None
    return Path(platformdirs.user_cache_dir("identity-hub", appauthor=False)) / "geo"


async def _acquire(attempt: Callable[[], bool]) -> None:
    """Повторять попытку взять блокировку. Событие asyncio не годится: её держит поток или процесс."""
    while True:
        if attempt():
            return
        await asyncio.sleep(LOCK_POLL)


@asynccontextmanager
async def _holding(lock: threading.Lock) -> AsyncIterator[None]:
    """Блокировка между потоками и задачами: ожидание не держит цикл asyncio."""
    await _acquire(lambda: lock.acquire(blocking=False))
    try:
        yield
    finally:
        lock.release()


def _try_lock(fd: int) -> bool:
    if sys.platform == "win32":
        import msvcrt

        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@asynccontextmanager
async def _file_lock(path: Path) -> AsyncIterator[None]:
    """Блокировка между процессами на файле `path`; снимается и при падении процесса."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        await _acquire(lambda: _try_lock(fd))
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _country_of(record: Any) -> str | None:
    """Код страны из записи базы: DB-IP и MaxMind — `country.iso_code`, IPinfo — `country_code`."""
    if not isinstance(record, dict):
        return None
    country = record.get("country")
    code = country.get("iso_code") if isinstance(country, dict) else record.get("country_code")
    try:
        return normalize_country(code) if isinstance(code, str) else None
    except ValidationFailed:
        return None


def _public_address(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(address.strip().removeprefix("[").removesuffix("]"))
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip if ip.is_global and not ip.is_multicast else None


def _lookup(reader: Reader, address: str) -> str | None:
    ip = _public_address(address)
    if ip is None:
        return None
    try:
        return _country_of(reader.get(ip))
    except (ValueError, TypeError, LookupError, RuntimeError):
        # Адрес IPv6 в базе только IPv4 или повреждённая запись (InvalidDatabaseError) — «не определено».
        return None


def _unpack(data: bytes) -> bytes:
    if data[:2] != b"\x1f\x8b":
        return data
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            unpacked = stream.read(MAX_DATABASE_BYTES + 1)
    except (OSError, EOFError, zlib.error):
        raise ValidationFailed("файл базы: архив gzip повреждён") from None
    if len(unpacked) > MAX_DATABASE_BYTES:
        raise ValidationFailed("файл базы больше допустимого размера")
    return unpacked


def _open(data: bytes) -> Reader:
    maxminddb = _maxminddb()
    try:
        return maxminddb.open_database(io.BytesIO(data), maxminddb.MODE_FD)  # type: ignore[no-any-return]
    except Exception:
        raise ValidationFailed("файл базы: это не файл MMDB") from None


def _describe(reader: Reader, size: int, updated_at: datetime | None) -> GeoInfo:
    metadata = reader.metadata()
    built_at = datetime.fromtimestamp(metadata.build_epoch, UTC) if metadata.build_epoch else None
    return GeoInfo(True, str(metadata.database_type) or None, built_at, updated_at, size)


def _verified(data: bytes) -> tuple[bytes, Reader]:
    """Открыть файл и проверить: это MMDB, в нём страны, известные адреса находятся."""
    if not data:
        raise ValidationFailed("файл базы пуст")
    data = _unpack(data)
    if len(data) > MAX_DATABASE_BYTES:
        raise ValidationFailed("файл базы больше допустимого размера")
    reader = _open(data)
    # В базе только IPv4 адреса IPv6 не ищутся: такие адреса получат «не определено».
    ipv6 = reader.metadata().ip_version == 6
    known = [address for address in KNOWN_ADDRESSES if ipv6 or ":" not in address]
    missing = [address for address in known if _lookup(reader, address) is None]
    if missing:
        raise ValidationFailed(f"в базе нет стран для известных адресов: {', '.join(missing)}")
    return data, reader


async def _urllib_fetch(url: str) -> bytes:
    def fetch() -> bytes:
        request = urllib.request.Request(url, headers={"User-Agent": "identity-hub"})
        with urllib.request.urlopen(request, timeout=120) as response:
            data: bytes = response.read(MAX_DATABASE_BYTES + 1)
        if len(data) > MAX_DATABASE_BYTES:
            raise ValueError("файл больше допустимого размера")
        return data

    return await asyncio.to_thread(fetch)


def _months(now: datetime) -> list[str]:
    previous = now.replace(day=1) - timedelta(days=1)
    return [f"{now:%Y-%m}", f"{previous:%Y-%m}"]


class GeoDatabase:
    """Файл базы стран в каталоге `directory` (без него — `default_directory()`).

    Файл читается в память один раз и не держится открытым. Перед каждым определением
    проверяется размер и время изменения файла: замена, в том числе ручная, подхватывается
    без перезапуска. Нет файла или он не читается — страна «не определено».
    """

    def __init__(
        self,
        directory: str | os.PathLike[str] | None = None,
        *,
        fetch: Fetch | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        _maxminddb()
        self.directory = Path(directory) if directory is not None else default_directory()
        self.path = self.directory / DATABASE_FILE
        self._fetch = fetch or _urllib_fetch
        self._clock = clock or (lambda: datetime.now(UTC))
        self._loaded = _Loaded(None, None, GeoInfo(False))
        self._lock = asyncio.Lock()
        self._ensure_lock = threading.Lock()
        self._fetching = False
        self._last_error: str | None = None
        self._last_attempt_at: datetime | None = None

    def _stat_key(self) -> tuple[int, int, int] | None:
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size, stat.st_ino)

    def _current(self) -> _Loaded:
        key = self._stat_key()
        loaded = self._loaded
        if key == loaded.key:
            return loaded
        if key is None:
            loaded = _Loaded(None, None, GeoInfo(False))
        else:
            try:
                data = self.path.read_bytes()
                reader = _open(_unpack(data))
                updated_at = datetime.fromtimestamp(key[0] / 1e9, UTC)
                loaded = _Loaded(key, reader, _describe(reader, len(data), updated_at))
            except (OSError, ValidationFailed) as exc:
                _logger.warning("Файл базы стран %s не читается: %s", self.path, exc)
                loaded = _Loaded(key, None, GeoInfo(False))
        self._loaded = loaded
        return loaded

    def country(self, address: str) -> str | None:
        """Код страны адреса. Домен, частный или служебный адрес, нет базы — `None`."""
        reader = self._current().reader
        return _lookup(reader, address) if reader is not None else None

    def countries(self, addresses: Iterable[str]) -> list[str | None]:
        """То же для списка: файл проверяется один раз на весь список."""
        reader = self._current().reader
        if reader is None:
            return [None for _ in addresses]
        return [_lookup(reader, address) for address in addresses]

    def info(self) -> GeoInfo:
        """Название базы, дата сборки и замены, размер, признак «старше двух месяцев», автоскачивание."""
        info = self._current().info
        if info.available:
            age_from = info.built_at or info.updated_at
            info = replace(info, stale=age_from is not None and self._clock() - age_from > STALE_AFTER)
        return replace(
            info,
            fetching=self._fetching,
            last_error=self._last_error,
            last_attempt_at=self._last_attempt_at,
        )

    async def install(self, data: bytes) -> GeoInfo:
        """Заменить базу файлом MMDB (можно `.gz`). Неверный файл — `ValidationFailed`, прежний цел."""
        async with self._lock:
            content, reader = await asyncio.to_thread(_verified, data)
            key = await asyncio.to_thread(self._replace, content)
            updated_at = datetime.fromtimestamp(key[0] / 1e9, UTC)
            self._loaded = _Loaded(key, reader, _describe(reader, len(content), updated_at))
            self._last_error = None
            return self.info()

    def _replace(self, content: bytes) -> tuple[int, int, int]:
        self.directory.mkdir(parents=True, exist_ok=True)
        candidate = self.directory / f".{DATABASE_FILE}.{uuid4().hex}.tmp"
        try:
            with candidate.open("xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(candidate, self.path)
        finally:
            candidate.unlink(missing_ok=True)
        key = self._stat_key()
        if key is None:  # pragma: no cover - файл удалили сразу после замены
            raise OSError(f"файл базы {self.path} пропал после замены")
        return key

    async def download(self) -> GeoInfo:
        """Скачать DB-IP Lite (страны) за текущий месяц или, если его ещё нет, за прошлый.

        Новый файл проверяется и только потом заменяет прежний. Любая ошибка —
        `GeoDownloadFailed`, прежний файл не тронут.
        """
        problems: list[str] = []
        for month in _months(self._clock()):
            url = DBIP_URL.format(month=month)
            try:
                data = await self._fetch(url)
            except Exception as exc:
                problems.append(f"{url}: {exc}")
                continue
            try:
                return await self.install(data)
            except (ValidationFailed, OSError) as exc:
                raise GeoDownloadFailed(f"скачанная база не прошла проверку: {exc}") from exc
        raise GeoDownloadFailed("не удалось скачать базу DB-IP: " + "; ".join(problems))

    def _needs_fetch(self) -> bool:
        if self._stat_key() is not None:
            return False
        if self._last_error is None or self._last_attempt_at is None:
            return True
        return self._clock() - self._last_attempt_at >= RETRY_AFTER

    async def ensure(self) -> GeoInfo:
        """Скачать базу, если файла нет; файл есть — ничего не делает и в сеть не ходит.

        Скачивание то же, что `download`. Одновременно идёт одно: параллельные вызовы из задач
        и потоков ждут его, другие процессы — по блокировке файла `.country.mmdb.lock` в каталоге.
        Ошибка не бросается: она в `info().last_error`, повтор не раньше чем через час.
        """
        if not self._needs_fetch():
            return self.info()
        async with _holding(self._ensure_lock):
            if not self._needs_fetch():
                return self.info()
            self._fetching = True
            self._last_attempt_at = self._clock()
            try:
                async with _file_lock(self.directory / LOCK_FILE):
                    # Пока ждали блокировку, файл мог скачать другой процесс.
                    if self._stat_key() is None:
                        await self.download()
                self._last_error = None
            except Exception as exc:
                self._last_error = str(exc) or type(exc).__name__
                _logger.warning("База стран не скачана, повтор через час: %s", self._last_error)
            finally:
                self._fetching = False
        return self.info()


def _host(item: str | ProxyCreate) -> str | None:
    if isinstance(item, ProxyCreate):
        return item.host
    try:
        return parse_proxy_url(item).host
    except ValidationFailed:
        return None


def _countries(lookup: CountryLookup | None, hosts: Sequence[str | None]) -> list[str | None]:
    if lookup is None:
        return [None for _ in hosts]
    if isinstance(lookup, GeoDatabase):
        found = iter(lookup.countries([host for host in hosts if host is not None]))
        return [next(found) if host is not None else None for host in hosts]
    return [lookup.country(host) if host is not None else None for host in hosts]


def proxy_countries(
    items: Sequence[str | ProxyCreate], lookup: CountryLookup | None
) -> list[tuple[str | None, str | None]]:
    """Страна и источник каждой строки: заданные в записи или найденные по адресу (`proxy_ip`)."""
    found = _countries(
        lookup,
        [
            None if isinstance(item, ProxyCreate) and item.country is not None else _host(item)
            for item in items
        ],
    )
    result: list[tuple[str | None, str | None]] = []
    for item, code in zip(items, found, strict=True):
        if isinstance(item, ProxyCreate) and item.country is not None:
            result.append((item.country, item.country_source or "manual"))
        else:
            result.append((code, "proxy_ip") if code is not None else (None, None))
    return result


def with_countries(
    items: Iterable[str | ProxyCreate], lookup: CountryLookup | None
) -> list[str | ProxyCreate]:
    """Записи для `proxies.check` и `proxies.create_many` со страной по базе.

    Проверка и запись берут страну из этой функции: что видел человек, то и записано.
    Заданная в записи страна сохраняется, строка с ошибкой разбора остаётся как есть.
    """
    entries = list(items)
    result: list[str | ProxyCreate] = []
    for item, (country, source) in zip(entries, proxy_countries(entries, lookup), strict=True):
        if country is None or (isinstance(item, ProxyCreate) and item.country is not None):
            result.append(item)
        elif isinstance(item, ProxyCreate):
            result.append(replace(item, country=country, country_source=source))
        else:
            result.append(ProxyCreate.from_url(item, country=country, country_source=source))
    return result


async def assign_countries(
    space: SpaceHandle, lookup: CountryLookup, *, actor: str, page_size: int = 200
) -> CountryAssignment:
    """Определить страну прокси пространства без страны и с источником `proxy_ip`.

    Пишет через `space.proxies.update` с источником `proxy_ip`, поэтому страна с источником
    `manual` или `exit_ip` не перезаписывается. Если по новой базе страна не найдена,
    прежняя страна `proxy_ip` остаётся: прокси попадает в `unknown`.
    """
    checked = updated = unknown = 0
    after: str | None = None
    while True:
        page = await space.proxies.list(limit=page_size, after=after)
        targets = [proxy for proxy in page.items if proxy.country_source in (None, "proxy_ip")]
        for proxy, code in zip(targets, _countries(lookup, [p.host for p in targets]), strict=True):
            checked += 1
            if code is None:
                unknown += 1
            elif code != proxy.country and await _set_country(space, proxy.id, code, actor):
                updated += 1
        if page.next_cursor is None:
            return CountryAssignment(checked, updated, unknown)
        after = page.next_cursor


async def _set_country(space: SpaceHandle, proxy_id: UUID, code: str, actor: str) -> bool:
    try:
        stored = await space.proxies.update(proxy_id, country=code, country_source="proxy_ip", actor=actor)
    except NotFound:
        return False
    return stored.country == code and stored.country_source == "proxy_ip"
