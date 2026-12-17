"""Дымовая проверка сценариев замера чисел фильтров."""

from __future__ import annotations

import pytest
from benchmarks.account_facets import run

pytestmark = pytest.mark.pg


@pytest.mark.timeout(19)
async def test_account_facets_benchmark(database_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    await run(database_url, [200], 1, explain=True)

    stdout = capsys.readouterr().out
    assert "повторы=1" in stdout
    assert "200: сверено значений — 30, timed_out=True" in stdout
    assert "Buffers:" in stdout
    assert "| Сценарий, p50 / p95 (мс) | 200 |" in stdout
    assert sum(line.startswith("| ") for line in stdout.splitlines()) == 7
