"""BN5.2 (CF2.8): `identity-hub fields init-history` поверх `space.fields.init_history`."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from identity_hub import IdentityCreate, IdentityHub
from identity_hub.cli import _parser, main
from identity_hub.testing import MemoryStore
from identity_hub.testing.memory import MemoryTx
from tests.fixtures.field_history import LEDGER, LEVEL

pytestmark = pytest.mark.unit

ME = __name__
_STORE = MemoryStore()


def ledger_factory() -> IdentityHub:
    return IdentityHub(store=_STORE, services=[LEDGER])


async def _seed() -> None:
    """Аккаунты со значениями, записанными до включения истории."""
    hub = ledger_factory()
    await hub.start()
    for slug, level in (("alpha", 4), ("beta", 2)):
        space = hub.space(slug, create=True)
        await space.identities.create(
            IdentityCreate(service=LEDGER, external_ref=slug, profile={"level": level}), actor="test"
        )
    _STORE._state.field_changes.clear()
    await hub.aclose()


async def _levels(slug: str) -> list[object]:
    hub = ledger_factory()
    await hub.start()
    space = hub.space(slug)
    identity = await space.identities.get_by_ref(LEDGER, slug)
    async with space._tx(own=True) as tx:
        assert isinstance(tx, MemoryTx)
        rows = await tx.list_field_changes(identity.id, LEVEL)
    await hub.aclose()
    return [(row.kind, row.new_num) for row in rows]


def test_init_history_command(capsys: pytest.CaptureFixture[str]) -> None:
    asyncio.run(_seed())
    factory = ["--factory", f"{ME}:ledger_factory"]

    assert main(["fields", *factory, "init-history", "--space", "alpha", "--batch-size", "1"]) == 0
    assert capsys.readouterr().out.splitlines() == ["alpha ledger: 1", "written: 1"]
    assert asyncio.run(_levels("beta")) == []

    assert main(["fields", *factory, "init-history"]) == 0  # все пространства и сервисы с историей
    out = capsys.readouterr().out.splitlines()
    assert sorted(out[:-1]) == ["alpha ledger: 0", "beta ledger: 1"] and out[-1] == "written: 1"
    assert asyncio.run(_levels("alpha")) == [("initial", Decimal(4))]  # повтор без дублей
    assert asyncio.run(_levels("beta")) == [("initial", Decimal(2))]


@pytest.mark.parametrize(
    "argv",
    [
        ["fields", "--factory", f"{ME}:ledger_factory"],
        ["fields", "--factory", f"{ME}:ledger_factory", "init-history", "--batch-size", "0"],
    ],
)
def test_init_history_usage_errors(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(argv)

    assert exc.value.code == 2
    assert capsys.readouterr().err


def test_init_history_parses() -> None:
    args = _parser().parse_args(["fields", "--factory", "app:hub", "init-history", "--service", "ledger"])

    assert (args.command, args.fields_command, args.service, args.batch_size) == (
        "fields",
        "init-history",
        "ledger",
        500,
    )
