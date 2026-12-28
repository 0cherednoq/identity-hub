"""Командная строка `identity-hub` (ТЗ P9.2)."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import cast
from urllib.parse import urlsplit

from identity_hub.errors import IdentityHubError, describe_error, exit_code
from identity_hub.hub import IdentityHub
from identity_hub.metrics import record_metric

Factory = Callable[[], IdentityHub | Awaitable[IdentityHub]]

logger = logging.getLogger("identity_hub")

DATABASE_URL_ENV = "IDENTITY_HUB_DATABASE_URL"
# прямой адрес PostgreSQL для миграций, когда приложение ходит через PgBouncer в режиме транзакций
MIGRATE_URL_ENV = "IDENTITY_HUB_MIGRATE_DATABASE_URL"
DAEMON_BACKOFF_BASE = 1.0  # пауза после первого сбоя тика, секунды; дальше удваивается
DAEMON_BACKOFF_MAX = 60.0
MAINTENANCE_INTERVAL = 1.0


class _UsageError(Exception):
    """Ошибка аргументов командной строки: код 2 и справка argparse."""


class _FactoryError(Exception):
    """Фабрика хаба завершилась ошибкой; текст исключения фабрики не сохраняется (R2-S18)."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="identity-hub")
    parser.add_argument("--version", action="store_true", help="показать версию")
    sub = parser.add_subparsers(dest="command")

    migrate = sub.add_parser("migrate", help="применить миграции Identity Hub")
    migrate.add_argument(
        "--url",
        help=f"URL базы; пароль в аргументе виден в списке процессов — надёжнее {DATABASE_URL_ENV}",
    )
    migrate.add_argument("--db-schema")
    migrate.add_argument("--revision", default="head")

    dispatcher = sub.add_parser("dispatcher", help="запустить диспетчер событий")
    _factory_argument(dispatcher)
    dispatcher.add_argument("--once", action="store_true", help="обработать видимую очередь и выйти")

    maintenance = sub.add_parser("maintenance", help="запустить фоновые задачи обслуживания")
    _factory_argument(maintenance)
    maintenance.add_argument("--once", action="store_true", help="один полный цикл и выход")

    doctor = sub.add_parser("doctor", help="проверить денормализацию и счётчики")
    _factory_argument(doctor)
    doctor.add_argument("--fix", action="store_true", help="исправить найденные расхождения")
    doctor_sub = doctor.add_subparsers(dest="doctor_command")
    renormalize = doctor_sub.add_parser(
        "renormalize", help="пересчитать normalized_ref после смены normalize_ref_version сервиса"
    )
    _factory_argument(renormalize, inherited=True)
    renormalize.add_argument("--service", required=True, help="имя сервиса")
    renormalize.add_argument("--batch-size", type=int, default=1000)
    rollups = sub.add_parser("rollups", help="перестроить или очистить временные роллапы")
    _factory_argument(rollups)
    action = rollups.add_mutually_exclusive_group(required=True)
    action.add_argument("--rebuild", action="store_true", help="перестроить диапазон из ih_events")
    action.add_argument(
        "--purge-minutes", action="store_true", help="удалить минутные корзины старше 48 часов"
    )
    rollups.add_argument("--space", help="slug пространства для --rebuild")
    rollups.add_argument("--start", help="начало диапазона ISO 8601 для --rebuild")
    rollups.add_argument("--end", help="конец диапазона ISO 8601 для --rebuild")
    rollups.add_argument(
        "--force",
        action="store_true",
        help="перестроить диапазон старше срока хранения событий: его история будет стёрта",
    )
    rollups.add_argument("--before", help="необязательная граница ISO 8601 для --purge-minutes")
    _yes_argument(rollups)

    snapshots = sub.add_parser("snapshots", help="создать или очистить почасовые снимки состояния")
    _factory_argument(snapshots)
    snapshot_action = snapshots.add_mutually_exclusive_group(required=True)
    snapshot_action.add_argument(
        "--backfill-current",
        action="store_true",
        help="снять только текущее состояние без синтетической истории",
    )
    snapshot_action.add_argument("--purge", action="store_true", help="удалить старые снимки")
    snapshots.add_argument("--before", help="граница ISO 8601 для --purge")
    _yes_argument(snapshots)

    fields = sub.add_parser("fields", help="журнал изменений полей с history=True")
    _factory_argument(fields)
    fields_sub = fields.add_subparsers(dest="fields_command")
    init_history = fields_sub.add_parser(
        "init-history", help="записать текущие значения полей с историей как initial"
    )
    _factory_argument(init_history, inherited=True)
    init_history.add_argument("--space", help="slug пространства; без него — все пространства")
    init_history.add_argument("--service", help="имя сервиса; без него — все сервисы с историей полей")
    init_history.add_argument("--batch-size", type=int, default=500)

    geo = sub.add_parser("geo", help="база стран по IP (нужен identity-hub[geo])")
    geo_sub = geo.add_subparsers(dest="geo_command")
    fetch = geo_sub.add_parser("fetch", help="скачать базу DB-IP Lite, если её нет")
    _geo_dir_argument(fetch)
    fetch.add_argument("--force", action="store_true", help="скачать заново, даже если файл есть")
    geo_info = geo_sub.add_parser("info", help="что лежит: название, дата, размер")
    _geo_dir_argument(geo_info)
    geo_sub.add_parser("path", help="куда кладётся файл базы по умолчанию")
    remove = geo_sub.add_parser("remove", help="удалить файл базы")
    _geo_dir_argument(remove)
    return parser


def _geo_dir_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dir", help="каталог базы; по умолчанию IDENTITY_HUB_GEO_DIR или кеш пользователя")


def _factory_argument(parser: argparse.ArgumentParser, *, inherited: bool = False) -> None:
    parser.add_argument(
        "--factory",
        # у вложенной команды значение по умолчанию не должно затирать `--factory` родительской
        default=argparse.SUPPRESS if inherited else os.environ.get("IDENTITY_HUB_FACTORY"),
        help="фабрика IdentityHub в формате package.module:callable (или IDENTITY_HUB_FACTORY)",
    )


def _yes_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--yes", action="store_true", help="подтвердить команду, которая удаляет или перезаписывает данные"
    )


def _check_arguments(args: argparse.Namespace) -> None:
    """Проверить и разобрать аргументы до подключения к базе; ошибки — только `_UsageError`."""
    command = args.command
    if command == "migrate":
        if not _migrate_url(args):
            raise _UsageError(f"укажите --url, {MIGRATE_URL_ENV} или {DATABASE_URL_ENV}")
        return
    if command == "doctor" and args.doctor_command == "renormalize" and args.batch_size < 1:
        raise _UsageError("--batch-size должен быть положительным")
    if command == "geo" and args.geo_command is None:
        raise _UsageError("укажите команду geo: fetch, info, path или remove")
    if command == "fields":
        if args.fields_command is None:
            raise _UsageError("укажите команду fields: init-history")
        if args.batch_size < 1:
            raise _UsageError("--batch-size должен быть положительным")
    destructive: str | None = None
    if command == "rollups":
        if args.rebuild:
            if not args.space or not args.start or not args.end:
                raise _UsageError("--rebuild требует --space, --start и --end")
            args.start = _aware_datetime("--start", args.start)
            args.end = _aware_datetime("--end", args.end)
            destructive = "rollups --rebuild заменяет корзины диапазона"
        else:
            destructive = "rollups --purge-minutes удаляет минутные корзины"
        args.before = _aware_datetime("--before", args.before) if args.before else None
    if command == "snapshots":
        args.before = _aware_datetime("--before", args.before) if args.before else None
        if args.purge:
            destructive = "snapshots --purge удаляет снимки состояния"
    if destructive and not args.yes:
        raise _UsageError(f"{destructive}; для подтверждения добавьте --yes")


def _load_factory(spec: str | None) -> Factory:
    if not spec or ":" not in spec:
        raise _UsageError("укажите --factory package.module:callable")
    module_name, attribute = spec.split(":", 1)
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name and (module_name == exc.name or module_name.startswith(f"{exc.name}.")):
            raise _UsageError(f"модуль фабрики {module_name} не найден") from None
        raise _FactoryError(f"импорт модуля фабрики: {describe_error(exc)}") from None
    except Exception as exc:
        # текст чужого исключения не печатается: в нём бывают URL с паролем и ключи
        raise _FactoryError(f"импорт модуля фабрики: {describe_error(exc)}") from None
    value = getattr(module, attribute, None)
    if not callable(value):
        raise _UsageError(f"{spec}: в модуле нет вызываемого объекта {attribute}")
    return cast(Factory, value)


async def _hub(spec: str | None) -> IdentityHub:
    factory = _load_factory(spec)
    try:
        value = factory()
        hub = await value if inspect.isawaitable(value) else value
    except IdentityHubError:
        raise
    except Exception as exc:
        raise _FactoryError(describe_error(exc)) from None
    if not isinstance(hub, IdentityHub):
        raise _FactoryError("фабрика должна вернуть IdentityHub")
    await hub.start()
    return hub


async def _daemon(
    hub: IdentityHub, name: str, tick: Callable[[], Awaitable[object]], interval: float
) -> None:
    """Бесконечный цикл фонового процесса: сбой тика не завершает процесс (R2-F16).

    Ошибка логируется без текста исключения, пауза перед повтором удваивается до
    `DAEMON_BACKOFF_MAX`. Успешный тик или долгая работа до сбоя возвращают паузу к началу.
    """
    failures = 0
    while True:
        started = hub.clock.monotonic()
        try:
            await tick()
        except Exception as exc:
            if hub.clock.monotonic() - started > DAEMON_BACKOFF_MAX:
                failures = 0  # до сбоя цикл долго работал: это новая неполадка
            failures += 1
            pause = min(DAEMON_BACKOFF_MAX, DAEMON_BACKOFF_BASE * 2 ** min(failures - 1, 16))
            logger.error("%s: сбой цикла (%s), повтор через %.0f с", name, describe_error(exc), pause)
            record_metric(
                hub.metrics,
                "counter",
                "identity_hub_failures_total",
                space="",
                service="",
                scope=name,
                reason="daemon_tick",
            )
        else:
            failures = 0
            pause = interval
        await hub.clock.sleep(pause)


def _migrate_url(args: argparse.Namespace) -> str | None:
    """Адрес для миграций: `--url`, затем отдельный прямой адрес, затем общий адрес базы."""
    return args.url or os.environ.get(MIGRATE_URL_ENV) or os.environ.get(DATABASE_URL_ENV)


async def _migrate(args: argparse.Namespace) -> int:
    from sqlalchemy.ext.asyncio import create_async_engine

    from identity_hub.postgres import migrate as migrations

    if args.url and _has_password(args.url):
        print(
            "предупреждение: пароль в --url виден в списке процессов; "
            f"передавайте адрес базы через {DATABASE_URL_ENV}",
            file=sys.stderr,
        )
    engine = create_async_engine(_migrate_url(args) or "")
    try:
        await migrations.migrate(engine, db_schema=args.db_schema, revision=args.revision)
    finally:
        await engine.dispose()
    return 0


def _has_password(url: str) -> bool:
    try:
        return bool(urlsplit(url).password)
    except ValueError:
        return False


async def async_main(args: argparse.Namespace) -> int:
    if args.command == "migrate":
        return await _migrate(args)
    if args.command == "geo":
        return await _geo(args)
    hub = await _hub(args.factory)
    try:
        return await _run(hub, args)
    finally:
        await hub.aclose()


async def _run(hub: IdentityHub, args: argparse.Namespace) -> int:
    if args.command == "dispatcher":
        if args.once:
            print(await hub.dispatcher.drain())
            return 0
        await _daemon(hub, "dispatcher", hub.dispatcher.run, 0.0)
    if args.command == "maintenance":
        if args.once:
            maintenance_report = await hub.maintenance.run_all()
            print(maintenance_report.total)
            return 0
        # цикл поверх hub.workers.maintenance.run_once (IMP-20, D-327)
        batch = hub.maintenance.schedule.batch_size
        await _daemon(
            hub,
            "maintenance",
            lambda: hub.workers.maintenance.run_once(limit=batch),
            MAINTENANCE_INTERVAL,
        )
    if args.command == "doctor":
        if args.doctor_command == "renormalize":
            return await _renormalize(hub, args)
        issues = await hub.doctor.check(fix=args.fix)
        for issue in issues:
            marker = "fixed" if args.fix else "issue"
            print(f"{marker}: {issue.space} {issue.kind} {issue.entity_id}")
        return 1 if issues and not args.fix else 0
    if args.command == "rollups":
        if args.rebuild:
            print(await hub._rollups.rebuild(args.space, args.start, args.end, force=args.force))
            return 0
        print(await hub._rollups.purge_minutes(before=args.before))
        return 0
    if args.command == "snapshots":
        if args.backfill_current:
            print(await hub._state_snapshots.backfill_current())
            return 0
        print(await hub._state_snapshots.purge(before=args.before))
        return 0
    if args.command == "fields":
        return await _init_history(hub, args)
    raise _UsageError("укажите команду")


async def _geo(args: argparse.Namespace) -> int:
    """Команды базы стран. Хаб и база данных не нужны."""
    # Отложенный импорт: ядро не тянет identity_hub.geo, исключение записано в import-linter.
    from identity_hub import geo

    try:
        geo._maxminddb()
        if args.geo_command == "path":
            print(geo.default_directory() / geo.DATABASE_FILE)
            return 0
        database = geo.GeoDatabase(args.dir)
    except ImportError as exc:
        print(f"error[geo_not_installed]: {exc}", file=sys.stderr)
        return 1
    if args.geo_command == "remove":
        if not database.path.exists():
            print(f"файла нет: {database.path}")
            return 0
        database.path.unlink()
        print(f"удалён: {database.path}")
        return 0
    if args.geo_command == "fetch":
        if args.force:
            try:
                await database.download()
            except geo.GeoDownloadFailed as exc:
                print(f"error[geo_download_failed]: {exc}", file=sys.stderr)
                return 1
        elif database.path.exists():
            print(f"уже есть: {database.path}")
        elif (await database.ensure()).last_error is not None:
            print(f"error[geo_download_failed]: {database.info().last_error}", file=sys.stderr)
            return 1
    info = database.info()
    print(f"файл: {database.path}")
    if not info.available:
        print("базы нет" if not database.path.exists() else "файл не читается")
        return 1
    print(f"база: {info.name}")
    print(f"собрана: {info.built_at.isoformat() if info.built_at else '-'}")
    print(f"скачана: {info.updated_at.isoformat() if info.updated_at else '-'}")
    print(f"размер: {info.size} байт")
    if info.stale:
        print("база старше двух месяцев")
    print(f"данные DB-IP Lite ({geo.DBIP_PAGE}), лицензия {geo.DBIP_LICENSE}")
    return 0


async def _init_history(hub: IdentityHub, args: argparse.Namespace) -> int:
    """Повторный запуск не пишет дублей и продолжает прерванный: печатает число строк по сервисам."""
    slugs = [args.space] if args.space else [info.slug for info in await hub.list_spaces()]
    if args.service:
        services = [args.service]
    else:
        services = [
            service.name
            for service in hub.services
            if any(field.history for field in service.fields.values())
        ]
    total = 0
    for slug in slugs:
        space = hub.space(slug)
        for service in services:
            written = await space.fields.init_history(service, batch_size=args.batch_size)
            print(f"{slug} {service}: {written}")
            total += written
    print(f"written: {total}")
    return 0


async def _renormalize(hub: IdentityHub, args: argparse.Namespace) -> int:
    report = await hub.doctor.renormalize(args.service, batch_size=args.batch_size)
    print(f"updated: {report.updated}")
    # только идентификаторы: значения ref (телефоны, email) в вывод не попадают
    for group in report.collisions:
        print("collision: " + " ".join(str(identity_id) for identity_id in group))
    for identity_id in report.invalid:
        print(f"invalid: {identity_id}")
    return 0 if report.complete else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.version:
        from identity_hub import __version__

        print(__version__)
        return 0
    if args.command is None:
        parser.error("укажите команду")
    try:
        _check_arguments(args)
        return asyncio.run(async_main(args))
    except _UsageError as exc:
        # только свои сообщения о разборе аргументов: исключения из кода сюда не попадают
        parser.error(str(exc))
    except IdentityHubError as exc:
        # код и сообщение без трассировки: сообщения ошибок не содержат секретов (S-8, IMP-13)
        print(f"error[{exc.code}]: {exc}", file=sys.stderr)
        return exit_code(exc)
    except _FactoryError as exc:
        print(f"error[factory_failed]: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # текст и трассировка — только в отладочный лог: в сообщении драйвера бывают URL и SQL
        logger.debug("identity-hub %s: необработанная ошибка", args.command, exc_info=True)
        print(f"error[internal]: {describe_error(exc)}", file=sys.stderr)
        return 1
    return 2


def _aware_datetime(option: str, value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise _UsageError(f"{option}: ожидается время в формате ISO 8601") from None
    if parsed.tzinfo is None:
        raise _UsageError(f"{option}: время должно содержать timezone offset")
    return parsed
