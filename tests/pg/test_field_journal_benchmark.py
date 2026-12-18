"""Дымовая проверка замера цены журнала полей."""

from __future__ import annotations

import pytest
from benchmarks.field_journal import run

pytestmark = pytest.mark.pg


@pytest.mark.timeout(19)
async def test_field_journal_benchmark(database_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    await run(database_url, accounts=3, repeats=2, import_size=40, import_runs=1)

    stdout = capsys.readouterr().out
    assert "повторы=2" in stdout
    # прогрев 20 и 2 измерения на каждый из трёх сценариев
    assert "записи: по 66 на вариант; строк change с журналом — 66, без журнала — 0" in stdout
    assert "импорт: строк initial на прогон с историей — 80, без истории — 0" in stdout
    assert "| Запись, p50 / p95 (мс) | без журнала | с журналом | прирост p50 |" in stdout
    assert "| Импорт 40 аккаунтов, с | прогон 1 |" in stdout
    lines = [line for line in stdout.splitlines() if line.startswith("| `")]
    assert [line.split("|")[1].strip() for line in lines] == ["`save`", "`patch`", "`increment`"]
