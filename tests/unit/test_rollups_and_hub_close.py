"""Core shutdown and transport ownership."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import SecretStr

from identity_hub import IdentityHub
from identity_hub.clock import FakeClock
from identity_hub.testing import MemoryStore, make_identity, make_service

pytestmark = pytest.mark.unit

START = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)


class _Transport:
    def __init__(self) -> None:
        self.closed = 0

    async def send_message(
        self, bot_token: SecretStr, chat_id: Any, text: str, *, thread_id: Any = None
    ) -> None:
        return None

    async def aclose(self) -> None:
        self.closed += 1


async def _hub(**options: Any) -> tuple[IdentityHub, FakeClock, Any]:
    clock = FakeClock(START)
    hub = IdentityHub(
        store=MemoryStore(),
        services=[make_service("svc")],
        clock=clock,
        **options,
    )
    await hub.start()
    return hub, clock, hub.space("s", "S", create=True)


async def test_aclose_flushes_buffers_and_closes_owned_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    from identity_hub import telegram_notify

    created: list[_Transport] = []

    def factory(**_kwargs: Any) -> _Transport:
        created.append(_Transport())
        return created[-1]

    monkeypatch.setattr(telegram_notify, "HttpTelegramTransport", factory)
    hub, _clock, space = await _hub()
    await make_identity(space, service="svc")
    pool = space.pools.define("p", service="svc")
    async with pool.lease(for_operation="work") as lease, lease.operation("work"):
        pass
    hub._record_lease_loss("s", "worker-1")

    await hub.aclose()
    await hub.aclose()  # повтор безопасен

    assert created[0].closed == 1
    assert not hub._lease_losses
    assert not hasattr(hub, "_metric_rollups")


async def test_user_transport_is_not_closed_and_hub_is_a_context_manager() -> None:
    transport = _Transport()
    clock = FakeClock(START)
    hub = IdentityHub(
        store=MemoryStore(),
        services=[make_service("svc")],
        clock=clock,
        telegram_transport=transport,
    )

    async with hub as entered:
        assert entered is hub
        await make_identity(hub.space("s", "S", create=True), service="svc")  # start() выполнен

    assert transport.closed == 0  # транспорт создал вызывающий — он его и закрывает
