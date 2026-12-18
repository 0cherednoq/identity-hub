"""Цена журнала полей на PostgreSQL 16: запись документа и импорт с историей и без неё.

Два сервиса отличаются только флагом `history=True` у полей. Неймспейс объявлен у обоих, поэтому
запись идёт одним путём: блокировка, проверка схемой, разница, документ. С журналом к нему
добавляются чтение «есть ли строки у поля» и вставка строки `change`.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.schema import DropSchema

from benchmarks.run import Latency, environment, measure
from identity_hub import DataField, DataNamespace, IdentityHub, ImportRecord, Service, SpaceHandle
from identity_hub.postgres.migrate import SCHEMA_HEAD, migrate

WARMUP = 20
NAMESPACE = "bench.wallet"
SCENARIOS = ("save", "patch", "increment")
VARIANTS = {"plain": "без журнала", "journal": "с журналом"}


class JournalWallet(BaseModel):
    coins: Annotated[int, DataField("Монеты", history=True)] = 0
    balance: Annotated[Decimal, DataField("Баланс", history=True)] = Decimal("0.00")
    label: Annotated[str, DataField("Метка", history=True), Field(max_length=64)] = ""


class PlainWallet(BaseModel):
    coins: Annotated[int, DataField("Монеты")] = 0
    balance: Annotated[Decimal, DataField("Баланс")] = Decimal("0.00")
    label: Annotated[str, DataField("Метка"), Field(max_length=64)] = ""


class JournalProfile(BaseModel):
    nickname: Annotated[str | None, DataField("Ник", history=True), Field(max_length=64)] = None
    level: Annotated[int, DataField("Уровень", history=True)] = 0


class PlainProfile(BaseModel):
    nickname: Annotated[str | None, DataField("Ник"), Field(max_length=64)] = None
    level: Annotated[int, DataField("Уровень")] = 0


SERVICES = {
    "plain": Service(
        name="bench_plain",
        title="Без журнала",
        profile=PlainProfile,
        data={NAMESPACE: DataNamespace(PlainWallet)},
    ),
    "journal": Service(
        name="bench_journal",
        title="С журналом",
        profile=JournalProfile,
        data={NAMESPACE: DataNamespace(JournalWallet)},
    ),
}
MODELS: dict[str, type[PlainWallet] | type[JournalWallet]] = {"plain": PlainWallet, "journal": JournalWallet}


def _records(prefix: str, count: int) -> list[ImportRecord]:
    return [
        ImportRecord(f"{prefix}-{index:06d}", profile={"nickname": f"n{index}", "level": index % 50 + 1})
        for index in range(count)
    ]


class _Writer:
    """Запись по кругу аккаунтов варианта; каждый вызов меняет одно поле `coins`."""

    def __init__(self, space: SpaceHandle, variant: str, ids: list[UUID], versions: dict[UUID, int]) -> None:
        self._space, self._model, self._ids, self._versions = space, MODELS[variant], ids, versions
        self._turn = 0
        self.writes = 0

    def _next(self) -> UUID:
        identity_id = self._ids[self._turn % len(self._ids)]
        self._turn += 1
        self.writes += 1
        return identity_id

    def _value(self) -> int:
        return 1_000 + self._turn  # растёт с каждым вызовом: значение всегда новое

    async def save(self) -> None:
        identity_id = self._next()
        self._versions[identity_id] = await self._space.data.save(
            identity_id,
            NAMESPACE,
            self._model(coins=self._value()),
            expected_version=self._versions[identity_id],
            actor="bench",
        )

    async def patch(self) -> None:
        identity_id = self._next()
        self._versions[identity_id] = await self._space.data.patch(
            identity_id, NAMESPACE, {"coins": self._value()}, actor="bench"
        )

    async def increment(self) -> None:
        identity_id = self._next()
        self._versions[identity_id] = await self._space.data.increment(
            identity_id, NAMESPACE, {"coins": 1}, actor="bench"
        )


async def _journal_counts(engine: AsyncEngine, schema: str) -> dict[tuple[str, str], int]:
    async with engine.connect() as conn:
        rows = await conn.exec_driver_sql(
            f'SELECT service, kind, count(*) AS total FROM "{schema}".ih_field_changes GROUP BY service, kind'
        )
        return {(row.service, row.kind): row.total for row in rows}


async def _measure_writes(
    engine: AsyncEngine, schema: str, space: SpaceHandle, accounts: int, repeats: int
) -> dict[str, dict[str, Latency]]:
    writers: dict[str, _Writer] = {}
    for variant, service in SERVICES.items():
        report = await space.imports.run(
            service=service, records=_records(f"write-{variant}", accounts), actor="bench"
        )
        versions = {
            identity_id: await space.data.save(
                identity_id, NAMESPACE, MODELS[variant](coins=1), expected_version=None, actor="bench"
            )
            for identity_id in report.created
        }
        writers[variant] = _Writer(space, variant, report.created, versions)
    before = await _journal_counts(engine, schema)

    results: dict[str, dict[str, Latency]] = {}
    for scenario in SCENARIOS:
        results[scenario] = {}
        for variant, writer in writers.items():  # варианты чередуются внутри каждого сценария
            operation: Callable[[], Awaitable[None]] = getattr(writer, scenario)
            results[scenario][variant] = await measure(operation, iterations=repeats, warmup=WARMUP)

    after = await _journal_counts(engine, schema)
    journal, plain = SERVICES["journal"].name, SERVICES["plain"].name
    changes = after.get((journal, "change"), 0) - before.get((journal, "change"), 0)
    if changes != writers["journal"].writes:
        raise AssertionError(f"строк change {changes}, записей с журналом {writers['journal'].writes}")
    if any(service == plain for service, _ in after):
        raise AssertionError("у сервиса без истории появились строки журнала")
    print(
        f"записи: по {writers['journal'].writes} на вариант; строк change с журналом — {changes}, "
        "без журнала — 0",
        flush=True,
    )
    return results


async def _measure_imports(
    engine: AsyncEngine, schema: str, space: SpaceHandle, size: int, runs: int
) -> dict[str, list[float]]:
    timings: dict[str, list[float]] = {variant: [] for variant in SERVICES}
    for run in range(runs):
        for variant, service in SERVICES.items():
            records = _records(f"import-{variant}-{run}", size)
            before = await _journal_counts(engine, schema)
            started = time.perf_counter()
            report = await space.imports.run(service=service, records=records, actor="bench")
            timings[variant].append(time.perf_counter() - started)
            if len(report.created) != size:
                raise AssertionError(f"импорт {variant}: создано {len(report.created)} из {size}")
            after = await _journal_counts(engine, schema)
            initial = after.get((service.name, "initial"), 0) - before.get((service.name, "initial"), 0)
            expected = 2 * size if variant == "journal" else 0  # ник и уровень каждого аккаунта
            if initial != expected:
                raise AssertionError(f"импорт {variant}: строк initial {initial}, ожидалось {expected}")
    print(f"импорт: строк initial на прогон с историей — {2 * size}, без истории — 0", flush=True)
    return timings


async def run(url: str, *, accounts: int, repeats: int, import_size: int, import_runs: int) -> None:
    """Мигрировать временную схему, измерить запись и импорт, вывести таблицы."""
    engine = create_async_engine(url, pool_size=1, max_overflow=0)
    schema = f"ih_journal_bench_{uuid4().hex}"
    try:
        async with engine.connect() as conn:
            pg = (await conn.exec_driver_sql("SELECT version()")).scalar_one()
            rows = await conn.exec_driver_sql(
                "SELECT name, setting FROM pg_settings WHERE name IN "
                "('fsync', 'synchronous_commit', 'full_page_writes', 'shared_buffers') ORDER BY name"
            )
            settings = {row.name: row.setting for row in rows}
        print(environment(), flush=True)
        print(
            f"{pg}; схема {SCHEMA_HEAD}; {settings}; аккаунтов для записи={accounts}; "
            f"прогрев={WARMUP}; повторы={repeats}; импорт={import_size} x {import_runs}",
            flush=True,
        )
        await migrate(engine, db_schema=schema)
        hub = IdentityHub(
            async_sessionmaker(engine, expire_on_commit=False),
            services=list(SERVICES.values()),
            db_schema=schema,
        )
        await hub.start()
        space = hub.space("bench", create=True)
        writes = await _measure_writes(engine, schema, space, accounts, repeats)
        imports = await _measure_imports(engine, schema, space, import_size, import_runs)
    finally:
        async with engine.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        await engine.dispose()
    _print_results(writes, imports, import_size)


def _number(value: float) -> str:
    return f"{value:.2f}".replace(".", ",")


def _print_results(writes: dict[str, dict[str, Latency]], imports: dict[str, list[float]], size: int) -> None:
    print("\n| Запись, p50 / p95 (мс) | " + " | ".join(VARIANTS.values()) + " | прирост p50 |")
    print("|---|---:|---:|---:|")
    for scenario, results in writes.items():
        cells = (f"{_number(results[v].p50_ms)} / {_number(results[v].p95_ms)}" for v in VARIANTS)
        growth = results["journal"].p50_ms / results["plain"].p50_ms - 1
        print(f"| `{scenario}` | " + " | ".join(cells) + f" | {growth:+.0%} |")
    runs = len(next(iter(imports.values())))
    title = "Импорт " + f"{size:,}".replace(",", " ") + " аккаунтов, с"
    print(f"\n| {title} | " + " | ".join(f"прогон {n + 1}" for n in range(runs)) + " |")
    print("|---|" + "---:|" * runs)
    labels = {"plain": "без истории", "journal": "с историей профиля"}
    for variant, timings in imports.items():
        print(f"| {labels[variant]} | " + " | ".join(_number(value) for value in timings) + " |")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", type=int, default=100, help="аккаунтов на вариант для записи")
    parser.add_argument("--repeats", type=int, default=500, help="измерений на сценарий записи")
    parser.add_argument("--import-size", type=int, default=10_000, help="аккаунтов в одном импорте")
    parser.add_argument("--import-runs", type=int, default=2, help="прогонов импорта на вариант")
    args = parser.parse_args()
    if min(args.accounts, args.repeats, args.import_size, args.import_runs) < 1:
        parser.error("все числа должны быть положительными")
    options: dict[str, Any] = {
        "accounts": args.accounts,
        "repeats": args.repeats,
        "import_size": args.import_size,
        "import_runs": args.import_runs,
    }
    url = os.environ.get("IH_BENCH_DATABASE_URL")
    if url:
        asyncio.run(run(url, **options))
    else:
        try:
            from testcontainers.community.postgres import PostgresContainer
        except ImportError:
            from testcontainers.postgres import PostgresContainer

        with PostgresContainer("postgres:16-alpine", driver="asyncpg").with_command(
            "postgres -c fsync=off -c synchronous_commit=off -c full_page_writes=off"
        ) as pg:
            asyncio.run(run(pg.get_connection_url(), **options))


if __name__ == "__main__":
    main()
