"""Замер фильтров аккаунтов на PostgreSQL 16 с воспроизводимым COPY seed."""

from __future__ import annotations

import argparse
import asyncio
import os
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from random import Random
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.schema import DropSchema

from benchmarks.run import Latency, environment, measure
from identity_hub import IdentityHub, Service, SpaceHandle
from identity_hub.domain.query import REGION_KEYS, SearchQuery, parse_query
from identity_hub.enums import AccountStatus, ProxyStatus
from identity_hub.postgres.migrate import SCHEMA_HEAD, migrate
from identity_hub.read.search import AccountSearchOptions
from identity_hub.store.facets import FACET_BLOCKS, REGION_COLUMNS

SEED = 20261217
WARMUP = 3
TIMEOUT = 0.001
# В сценариях a–c измеряем и запросы, которые уже вышли за штатный предел интерфейса.
MEASUREMENT_TIMEOUT = 60.0
SERVICE = Service(name="bench_accounts", title="Аккаунты для замера")
STATUS_QUERY = parse_query("lifecycle:ready standing:good")
PROXY_FILTER = AccountSearchOptions(proxy_status=frozenset({ProxyStatus.ALIVE}))
PROXY_COUNTRIES = ("DE", "PL", "UA", None)

_COPY_COLUMNS = {
    "ih_identities": (
        "id",
        "space_id",
        "service",
        "external_ref",
        "normalized_ref",
        "search_text",
        "lifecycle",
        "standing",
        "auth_state",
        "availability",
        "error_score",
        "fencing_seq",
        "event_seq",
        "created_at",
        "last_leased_at",
    ),
    "ih_proxies": (
        "id",
        "space_id",
        "pool",
        "scheme",
        "host",
        "port",
        "fingerprint",
        "status",
        "error_score",
        "fail_streak",
        "status_source",
        "country",
        "country_source",
        "max_identities",
        "bound_count",
        "payload",
    ),
    "ih_bindings": ("identity_id", "space_id", "proxy_id"),
    "ih_leases": (
        "lease_id",
        "identity_id",
        "space_id",
        "token",
        "fencing",
        "pool",
        "holder",
        "acquired_at",
        "heartbeat_at",
        "expires_at",
    ),
    "ih_region_states": (
        "identity_id",
        "space_id",
        "region",
        "key",
        "state",
        "change_source",
        "change_reason",
        "pinned_until",
        "synced_at",
        "version",
    ),
    "ih_credentials": (
        "id",
        "identity_id",
        "space_id",
        "payload",
        "last_verified_at",
        "last_rejected_at",
        "reject_code",
        "version",
    ),
    "ih_sessions": (
        "id",
        "identity_id",
        "space_id",
        "slot",
        "status",
        "payload",
        "last_verified_at",
        "last_rejected_at",
        "reject_code",
        "version",
        "written_by_fencing",
    ),
}


async def _seed(engine: AsyncEngine, schema: str, space_id: UUID, size: int) -> set[str]:
    rng = Random(SEED)
    rows: dict[str, list[tuple[Any, ...]]] = {table: [] for table in _COPY_COLUMNS}

    def new_id() -> UUID:
        return UUID(int=rng.getrandbits(128), version=4)

    async with engine.begin() as conn:
        now = (await conn.exec_driver_sql("SELECT now()")).scalar_one()
        tomorrow = now + timedelta(days=1)

        def checked_at() -> datetime | None:
            hours = rng.choice((None, 2, 10, 49, 100, 240, 720))
            return None if hours is None else now - timedelta(hours=hours)

        bindings = rows["ih_bindings"]
        for index in range(size):
            identity = new_id()
            lifecycle = rng.choices(("ready", "provisioning", "retired"), (85, 10, 5))[0]
            standing = rng.choices(
                ("good", "limited", "frozen", "appealing", "banned", "deleted"), (76, 10, 5, 3, 4, 2)
            )[0]
            auth = rng.choices(
                ("authenticated", "no_session", "logging_in", "challenge", "session_invalid"),
                (75, 10, 3, 4, 8),
            )[0]
            availability = rng.choices(("available", "paused", "cooling", "quarantined"), (82, 8, 7, 3))[0]
            leased = (lifecycle, standing, auth, availability) == (
                "ready",
                "good",
                "authenticated",
                "available",
            ) and rng.random() < 0.20
            acquired = now - timedelta(minutes=rng.randint(1, 60)) if leased else None
            ref = f"account-{index:06d}@example.test"
            rows["ih_identities"].append(
                (
                    identity,
                    space_id,
                    SERVICE.name,
                    ref,
                    ref,
                    ref,
                    lifecycle,
                    standing,
                    auth,
                    availability,
                    0.0,
                    int(leased),
                    0,
                    now - timedelta(minutes=index),
                    acquired,
                )
            )
            if rng.random() < 0.70:
                # Пять постоянных привязок на прокси. ID не зависит от выбранных статусов аккаунтов.
                bindings.append((identity, space_id, UUID(int=len(bindings) // 5 + 1)))
            if leased:
                rows["ih_leases"].append(
                    (
                        new_id(),
                        identity,
                        space_id,
                        new_id(),
                        1,
                        "work",
                        f"worker-{index % 100}",
                        acquired,
                        now,
                        tomorrow,
                    )
                )
            override = rng.random() < 0.08
            rows["ih_region_states"].append(
                (
                    identity,
                    space_id,
                    "standing",
                    "",
                    standing,
                    "override" if override else "probe",
                    "ручная правка для замера" if override else None,
                    tomorrow if override else None,
                    checked_at(),
                    1,
                )
            )
            if rng.random() < 0.90:
                verified = checked_at()
                rejected = now if rng.random() < 0.10 else None
                rows["ih_credentials"].append(
                    (
                        new_id(),
                        identity,
                        space_id,
                        '{"password":"benchmark"}',
                        verified,
                        rejected,
                        "invalid_credentials" if rejected else None,
                        1,
                    )
                )
            if auth in {"authenticated", "session_invalid"}:
                rejected = now if auth == "session_invalid" else None
                rows["ih_sessions"].append(
                    (
                        new_id(),
                        identity,
                        space_id,
                        "default",
                        "invalidated" if rejected else "active",
                        '{"auth_key":"benchmark"}',
                        checked_at(),
                        rejected,
                        "session_invalid" if rejected else None,
                        1,
                        int(leased),
                    )
                )

        countries = {"none"}
        for index, (proxy_id, bound) in enumerate(Counter(binding[2] for binding in bindings).items()):
            status = rng.choices(tuple(ProxyStatus), (78, 15, 7))[0]
            country = PROXY_COUNTRIES[index % len(PROXY_COUNTRIES)]
            if country is not None:
                countries.add(country)
            rows["ih_proxies"].append(
                (
                    proxy_id,
                    space_id,
                    "work",
                    "socks5",
                    f"proxy-{index}.example.test",
                    1080,
                    f"{index:064x}",
                    status,
                    0.0,
                    0,
                    "probe",
                    country,
                    "manual" if country is not None else None,
                    5,
                    bound,
                    "{}",
                )
            )

        driver = (await conn.get_raw_connection()).driver_connection
        if driver is None or not hasattr(driver, "copy_records_to_table"):
            raise RuntimeError("COPY для замера требует SQLAlchemy URL с драйвером asyncpg")
        for table, columns in _COPY_COLUMNS.items():
            await driver.copy_records_to_table(
                table, schema_name=schema, columns=columns, records=rows[table]
            )

    async with engine.begin() as conn:
        for table in _COPY_COLUMNS:
            await conn.exec_driver_sql(f'ANALYZE "{schema}".{table}')
    return countries


async def _verify(space: SpaceHandle, size: int, countries: set[str]) -> int:
    facets = await space.admin.account_facets(
        STATUS_QUERY, options=PROXY_FILTER, blocks=FACET_BLOCKS, timeout=MEASUREMENT_TIMEOUT
    )
    page = await space.admin.account_page(STATUS_QUERY, options=PROXY_FILTER)
    if facets.timed_out or facets.blocks is None or facets.total != page.total:
        raise AssertionError(f"{size}: total чисел фильтров {facets.total}, total страницы {page.total}")
    if set(facets.blocks) != set(FACET_BLOCKS):
        raise AssertionError(f"{size}: неполный набор блоков")
    uncounted = await space.admin.account_page(STATUS_QUERY, options=PROXY_FILTER, count=False)
    if (
        uncounted.total is not None
        or uncounted.items != page.items
        or len(page.items) != min(50, facets.total)
    ):
        raise AssertionError(f"{size}: страницы с total и без total расходятся")

    rng = Random(SEED)
    checked = 0
    for block, counts in facets.blocks.items():
        expected: set[str]
        if block in REGION_KEYS:
            expected = set(REGION_KEYS[block])
        elif block == "proxy":
            expected = {"none", *ProxyStatus}
        elif block == "proxy_country":
            expected = countries
        elif block == "account_status":
            expected = {status.value for status in AccountStatus}
        else:
            expected = {"yes", "no"}
        if counts.keys() != expected:
            raise AssertionError(f"{size}: неполный набор значений блока {block}")

        values = sorted(counts)
        if size > 10_000:
            values = rng.sample(values, 2)
        for value in values:
            query, options = STATUS_QUERY, PROXY_FILTER
            if block in REGION_COLUMNS:
                query = replace(query, regions={**query.regions, block: frozenset({value})})
            elif block == "proxy":
                options = AccountSearchOptions(
                    has_proxy=False if value == "none" else None,
                    proxy_status=frozenset() if value == "none" else frozenset({value}),
                )
            elif block == "leased":
                options = replace(options, leased=value == "yes")
            elif block == "proxy_country":
                options = replace(options, proxy_country=frozenset({value}))
            elif block == "has_override":
                options = replace(options, has_override=value == "yes")
            elif block == "account_status":
                options = replace(options, account_status=frozenset({value}))
            total = (await space.admin.account_page(query, options=options, limit=1)).total
            if counts[value] != total:
                raise AssertionError(
                    f"{size}, {block}={value}: число {counts[value]}, total страницы {total}"
                )
            checked += 1
    return checked


@contextmanager
def _force_slow_facets(engine: AsyncEngine) -> Iterator[None]:
    # Даже на маленьком объёме основной SELECT гарантированно длиннее 1 мс.
    # Повторный запрос только за total остаётся штатным.
    def delay(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_rest: Any) -> tuple[str, Any]:
        if " AS has_override_yes" in statement and statement.startswith("SELECT "):
            statement = statement.replace("SELECT ", "SELECT pg_sleep(0.01), ", 1)
        return statement, parameters

    event.listen(engine.sync_engine, "before_cursor_execute", delay, retval=True)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", delay)


async def _explain(engine: AsyncEngine, operation: Callable[[], Awaitable[Any]], slug: str) -> str:
    queries: list[tuple[str, Any]] = []
    jit_off = False

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_rest: Any) -> None:
        nonlocal jit_off
        if statement == "SET LOCAL jit = off":
            jit_off = True
        elif statement.startswith("SELECT ") and "ih_identities" in statement:
            queries.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        await operation()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    if not queries:
        raise AssertionError("для EXPLAIN не перехвачен ни один запрос")
    plans = []
    async with engine.begin() as conn:
        await conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        if jit_off:
            await conn.exec_driver_sql("SET LOCAL jit = off")
        await conn.exec_driver_sql("SELECT set_config('ih.space', $1, true)", (slug,))
        for statement, parameters in queries:
            rows = await conn.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS) " + statement, parameters)
            plans.append("\n".join(rows.scalars()))
    return "\n\n".join(plans)


async def _measure_size(
    engine: AsyncEngine, space: SpaceHandle, size: int, repeats: int, *, countries: set[str], explain: bool
) -> dict[str, Latency]:
    admin = space.admin
    status_blocks = tuple(REGION_COLUMNS)

    async def facets(
        query: str | SearchQuery, blocks: tuple[str, ...], options: AccountSearchOptions | None = None
    ) -> None:
        result = await admin.account_facets(
            query, blocks=blocks, options=options, timeout=MEASUREMENT_TIMEOUT
        )
        if result.timed_out:
            raise AssertionError(f"{size}: неожиданный тайм-аут для блоков {blocks}")

    scenarios: dict[str, Callable[[], Awaitable[Any]]] = {
        "a. Четыре статуса без фильтров": lambda: facets("", status_blocks),
        "b. Четыре статуса, два фильтра": lambda: facets(STATUS_QUERY, status_blocks),
        "c. Все блоки, три фильтра": lambda: facets(STATUS_QUERY, FACET_BLOCKS, PROXY_FILTER),
        "d. Страница без total": lambda: admin.account_page(STATUS_QUERY, options=PROXY_FILTER, count=False),
        "e. Страница с точным total": lambda: admin.account_page(STATUS_QUERY, options=PROXY_FILTER),
    }

    async def timed_out() -> None:
        result = await admin.account_facets(
            STATUS_QUERY, options=PROXY_FILTER, blocks=FACET_BLOCKS, timeout=TIMEOUT
        )
        if not result.timed_out or result.blocks is not None:
            raise AssertionError(f"{size}: ожидался timed_out=True без чисел по блокам")

    results = {}
    for label, operation in scenarios.items():
        results[label] = await measure(operation, iterations=repeats, warmup=WARMUP)
    with _force_slow_facets(engine):
        results["f. Вызов с тайм-аутом 1 мс"] = await measure(timed_out, iterations=repeats, warmup=WARMUP)
    print(f"{size:_}: сверено значений — {await _verify(space, size, countries)}, timed_out=True", flush=True)
    if explain:
        for label, operation in scenarios.items():
            plan = await _explain(engine, operation, (await space.ref()).slug)
            print(f"\n{size:_}, {label}\n\n```text\n{plan}\n```", flush=True)
    return results


async def run(url: str, sizes: list[int], repeats: int, *, explain: bool = False) -> None:
    """Мигрировать отдельную временную схему на каждый объём и вывести замеры."""
    engine = create_async_engine(url, pool_size=1, max_overflow=0)
    results: list[tuple[int, dict[str, Latency]]] = []
    try:
        async with engine.connect() as conn:
            pg = (await conn.exec_driver_sql("SELECT version()")).scalar_one()
            rows = await conn.exec_driver_sql(
                "SELECT name, setting FROM pg_settings WHERE name IN "
                "('jit', 'jit_above_cost', 'fsync', 'synchronous_commit', "
                "'full_page_writes', 'work_mem', 'shared_buffers') ORDER BY name"
            )
            settings = {row.name: row.setting for row in rows}
        print(environment(), flush=True)
        print(
            f"{pg}; схема {SCHEMA_HEAD}; {settings}; seed={SEED}; прогрев={WARMUP}; "
            f"повторы={repeats}; предел a–c={MEASUREMENT_TIMEOUT:g} с",
            flush=True,
        )
        for size in sizes:
            schema = f"ih_facets_bench_{uuid4().hex}"
            try:
                await migrate(engine, db_schema=schema)
                hub = IdentityHub(
                    async_sessionmaker(engine, expire_on_commit=False), services=[SERVICE], db_schema=schema
                )
                await hub.start()
                space = hub.space("bench", create=True)
                countries = await _seed(engine, schema, (await space.ref()).id, size)
                results.append(
                    (
                        size,
                        await _measure_size(
                            engine, space, size, repeats, countries=countries, explain=explain
                        ),
                    )
                )
            finally:
                async with engine.begin() as conn:
                    await conn.execute(DropSchema(schema, cascade=True, if_exists=True))
    finally:
        await engine.dispose()
        if results:
            _print_results(results)


def _print_results(results: list[tuple[int, dict[str, Latency]]]) -> None:
    print(
        "\n| Сценарий, p50 / p95 (мс) | "
        + " | ".join(f"{size:,}".replace(",", " ") for size, _ in results)
        + " |"
    )
    print("|---|" + "---:|" * len(results))
    for label in results[0][1]:
        cells = (f"{result[label].p50_ms:.2f} / {result[label].p95_ms:.2f}" for _, result in results)
        print(f"| {label} | " + " | ".join(cells) + " |")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default="640,10000,100000", help="объёмы через запятую")
    parser.add_argument("--repeats", type=int, default=25, help="число измерений на сценарий")
    parser.add_argument(
        "--explain", action="store_true", help="вывести EXPLAIN (ANALYZE, BUFFERS) вне замера"
    )
    args = parser.parse_args()
    try:
        sizes = [int(part) for part in args.sizes.split(",")]
    except ValueError:
        parser.error("--sizes принимает целые числа через запятую")
    if min(sizes) < 1 or args.repeats < 1:
        parser.error("--sizes и --repeats должны быть положительными")
    url = os.environ.get("IH_BENCH_DATABASE_URL")
    if url:
        asyncio.run(run(url, sizes, args.repeats, explain=args.explain))
    else:
        try:
            from testcontainers.community.postgres import PostgresContainer
        except ImportError:
            from testcontainers.postgres import PostgresContainer

        with PostgresContainer("postgres:16-alpine", driver="asyncpg").with_command(
            "postgres -c fsync=off -c synchronous_commit=off -c full_page_writes=off"
        ) as pg:
            asyncio.run(run(pg.get_connection_url(), sizes, args.repeats, explain=args.explain))


if __name__ == "__main__":
    main()
