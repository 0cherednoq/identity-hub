"""Daily-only collection does not run the hourly loop or create a Core hub."""

import sys
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from identity_hub.analytics import __main__ as cli
from identity_hub.analytics import collector as jobs
from identity_hub.analytics.model import Scope

SCOPES = (Scope(UUID(int=1), "mail"), Scope(UUID(int=2), "mail"))


async def test_collect_yesterday_uses_one_source_day_for_all_pairs(monkeypatch):
    source, target = MagicMock(), MagicMock()
    conn = source.connect.return_value.__aenter__.return_value
    result = MagicMock()
    result.scalar_one.return_value = datetime(2026, 12, 28, 23, 8, tzinfo=UTC)
    conn.execute = AsyncMock(return_value=result)
    expire = AsyncMock()
    publish = AsyncMock(return_value=True)
    monkeypatch.setattr(jobs, "purge", expire)
    collector = jobs.Collector(
        source, target, schema="identity", scopes=SCOPES, auth_day_zone="Europe/Kyiv", window="7d"
    )
    monkeypatch.setattr(collector, "collect_day", publish)
    day = await collector.collect_yesterday()
    assert day == date(2026, 12, 28)
    assert [item.args for item in publish.await_args_list] == [(scope, day) for scope in SCOPES]
    expire.assert_awaited_once_with(target, "7d")
    publish.return_value = False
    with pytest.raises(RuntimeError, match="outside"):
        await collector.collect_yesterday()


async def test_collect_day_command_is_explicit(monkeypatch):
    engines = [AsyncMock(), AsyncMock()]
    pool = MagicMock(side_effect=engines)
    monkeypatch.setattr(cli, "engine", pool)
    monkeypatch.setenv("IH_ANALYTICS_URL", "target")
    monkeypatch.setenv("IH_ANALYTICS_SOURCE_URL", "source")
    job = AsyncMock()
    monkeypatch.setattr(cli, "Collector", MagicMock(return_value=job))
    for args in (["run"], ["run", "--analytics", "off"]):
        monkeypatch.setattr(sys, "argv", ["analytics", *args])
        await cli.main()
    for args in ([], ["--auth-day-zone", "UTC", "--analytics", "off"]):
        monkeypatch.setattr(sys, "argv", ["analytics", "collect-day", *args])
        with pytest.raises(SystemExit):
            await cli.main()
    pool.assert_not_called()
    monkeypatch.setattr(
        sys, "argv", ["analytics", "collect-day", "--scope", f"{UUID(int=1)}:mail", "--auth-day-zone", "UTC"]
    )
    await cli.main()
    job.collect_yesterday.assert_awaited_once_with()
    job.run.assert_not_awaited()
    for engine in engines:
        engine.dispose.assert_awaited_once_with()
