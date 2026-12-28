"""Исходящие доставки маскируют пароли, сохраняя исходное событие в журнале."""

import json

import httpx
import pytest
import respx
from pydantic import SecretStr

from identity_hub import IdentityHub, Severity, SpaceHandle
from identity_hub.events import EventDraft

pytestmark = pytest.mark.conformance


class Telegram:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send_message(
        self, bot_token: SecretStr, chat_id: int | str, text: str, *, thread_id: int | None = None
    ) -> None:
        self.messages.append(text)


@respx.mock
async def test_outbound_redaction_keeps_journal_value(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    url = "https://webhook.example.test/identity"
    route = respx.post(url).mock(return_value=httpx.Response(204))
    telegram = Telegram()
    hub_under_test._notification_dispatcher.transport = telegram
    await space.webhooks.create(url=url, secret=SecretStr("signing"), event_types=["identity.updated"])
    channel = await space.notifications.create_telegram_channel(
        "ops", bot_token=SecretStr("1:test"), chat_id=1
    )
    await space.notifications.create_rule(
        name="updates",
        channel_id=channel.id,
        event_types=["identity.updated"],
        template="{actor}",
        min_severity=Severity.INFO,
        created_by="test",
    )
    async with space._tx() as tx:
        await space._emit(
            tx, EventDraft("identity.updated", actor="http://u:p@host", data={"reason": "http://u:p@host"})
        )
    await hub_under_test.dispatcher.drain()
    (entry,) = (await space.admin.event_page()).items
    assert entry.data["reason"] == "http://u:p@host"
    assert json.loads(route.calls.last.request.content)["data"]["reason"] == "http://[redacted]@host"
    assert telegram.messages == ["http://[redacted]@host"]
