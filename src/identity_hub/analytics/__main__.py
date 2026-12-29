"""Run with python -m identity_hub.analytics. No Core hub or dispatcher is created."""

import argparse
import asyncio
import os
from contextlib import AsyncExitStack
from uuid import UUID

from .collector import Collector
from .model import Scope
from .schema import migrate
from .storage import engine, purge


def _scope(value: str) -> Scope:
    space, _, service = value.partition(":")
    return Scope(UUID(space), service)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("migrate", "run", "collect-day", "purge"))
    parser.add_argument("--analytics", choices=("off", "hourly"), help="Mode for run (default: off)")
    parser.add_argument("--window", choices=("24h", "7d"), default="24h")
    parser.add_argument("--scope", type=_scope, action="append", metavar="SPACE_UUID:SERVICE")
    parser.add_argument("--source-schema", default="public")
    parser.add_argument("--auth-day-zone", help="Collect closed calendar days in this IANA timezone")
    parser.add_argument("--max-pairs", type=int, default=100)
    parser.add_argument("--max-bytes", type=int, default=256 * 1024 * 1024)
    args = parser.parse_args()
    if args.command == "run" and args.analytics in (None, "off"):
        return
    if args.command == "collect-day":
        if args.analytics is not None:
            parser.error("--analytics applies to run only")
        if not args.auth_day_zone:
            parser.error("collect-day requires --auth-day-zone")
    target_url = os.environ.get("IH_ANALYTICS_URL")
    source_url = os.environ.get("IH_ANALYTICS_SOURCE_URL")
    if not target_url:
        parser.error("Set IH_ANALYTICS_URL")
    async with AsyncExitStack() as stack:
        target = engine(target_url)
        stack.push_async_callback(target.dispose)
        if args.command == "migrate":
            await migrate(target)
        elif args.command == "purge":
            await purge(target, args.window)
        else:
            if not source_url or not args.scope:
                parser.error("Set IH_ANALYTICS_SOURCE_URL and specify --scope for each space and service")
            source = engine(source_url)
            stack.push_async_callback(source.dispose)
            collector = Collector(
                source,
                target,
                schema=args.source_schema,
                scopes=tuple(args.scope),
                window=args.window,
                auth_day_zone=args.auth_day_zone,
                max_pairs=args.max_pairs,
                max_bytes=args.max_bytes,
            )
            if args.command == "collect-day":
                await collector.collect_yesterday()
            else:
                await collector.run()


if __name__ == "__main__":
    asyncio.run(main())
