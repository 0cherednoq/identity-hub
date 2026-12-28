"""P1.8: каталог событий, маски, очистка секретов."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import SecretStr

from identity_hub.domain.redaction import redact_outbound
from identity_hub.domain.region_specs import AUTH, AVAILABILITY, LIFECYCLE, PROXY_HEALTH, STANDING
from identity_hub.domain.verification import VERIFICATION
from identity_hub.enums import Severity, Standing
from identity_hub.events import (
    CATALOG,
    Event,
    EventDraft,
    event_data,
    matches,
    matches_any,
    severity_at_least,
)
from tests.fixtures.services import TgCredentials

pytestmark = pytest.mark.unit


def test_catalog_covers_spec_and_region_events() -> None:
    # +proxy.secret.revealed (F1.6a), +proxy.checker.failed (F3.7a), +proxy.updated/deleted (F3.7b),
    # +proxy.disabled/enabled (C1.4a), +identity.diagnostic.started (AR2.2), +proxy.group.configured (PA1.2),
    # +space.updated (BN6.4)
    assert len([s for s in CATALOG.values() if s.external]) == 57
    assert CATALOG["space.updated"].group == "space"
    assert CATALOG["proxy.binding.policy_reconciled"].group == "proxy"
    assert CATALOG["proxy.group.configured"].group == "proxy"
    assert CATALOG["pool.capacity.ok"].severity is Severity.INFO
    assert CATALOG["proxy.disabled"].group == CATALOG["proxy.enabled"].group == "proxy"
    for spec in (LIFECYCLE, STANDING, AUTH, AVAILABILITY, PROXY_HEALTH, VERIFICATION):
        assert spec.event_type in CATALOG
    assert "identity.state.drift" in CATALOG
    assert CATALOG["identity.session.updated"].external
    assert CATALOG["identity.tier.reached"].group == "regions"
    assert CATALOG["identity.tier.lost"].group == "regions"
    assert CATALOG["admin.accounts.exported"].group == "admin"
    assert CATALOG["admin.events.exported"].group == "admin"
    assert CATALOG["admin.integration.changed"].group == "admin"
    assert CATALOG["admin.import.changed"].group == "admin"
    assert CATALOG["service.definition.disabled"].group == "service"
    assert not CATALOG["lease.acquired"].external
    assert not CATALOG["session.saved"].external


def test_draft_requires_catalog_type() -> None:
    with pytest.raises(ValueError):
        EventDraft(type="identity.exploded", actor="w")
    draft = EventDraft(type="pool.capacity.empty", actor="hub")
    assert draft.effective_severity is Severity.CRITICAL
    assert EventDraft(
        type="identity.standing.changed", actor="w", severity=Severity.WARNING
    ).effective_severity == (Severity.WARNING)


def test_masks() -> None:
    assert matches("pool.capacity.*", "pool.capacity.low")
    assert not matches("pool.capacity.*", "pool.capacityx")
    assert matches("*", "anything")
    assert matches("identity.linked", "identity.linked")
    assert not matches("identity.linked", "identity.unlinked")
    assert matches_any(["proxy.*", "identity.linked"], "proxy.status.changed")


def test_severity_ranks() -> None:
    assert severity_at_least("critical", "warning")
    assert severity_at_least("warning", "warning")
    assert not severity_at_least("info", "warning")


def test_event_data_preserves_values_and_normalizes() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    uid = uuid4()
    data = {
        "to": Standing.BANNED,
        "at": now,
        "id": uid,
        "password": "x",
        "nested": {"token": "t", "ok": 1, "blob": b"\x00"},
        "items": [SecretStr("s"), "fine"],
        "model": TgCredentials(phone="+1"),
        "empty_secret": None,
    }
    assert event_data(data) == {
        "to": "banned",
        "at": now.isoformat(),
        "id": str(uid),
        "password": "x",
        "nested": {"token": "t", "ok": 1, "blob": "<bytes>"},
        "items": ["s", "fine"],
        "model": {"phone": "+1", "password": None},
        "empty_secret": None,
    }


@given(
    secret_key=st.sampled_from(
        ["token", "password", "passwd", "secret", "auth_key", "cookie", "credential", "evidence", "totp"]
    ),
    value=st.one_of(st.text(), st.integers(), st.binary(), st.lists(st.text(), max_size=4)),
)
def test_scrub_property_redacts_secret_keys_at_any_depth(secret_key: str, value: object) -> None:
    cleaned = redact_outbound({"outer": [{"safe": True}, {secret_key: value}]})
    assert cleaned == {"outer": [{"safe": True}, {secret_key: "[redacted]"}]}


def test_event_to_dict() -> None:
    event = Event(
        id=1,
        event_id=uuid4(),
        type="identity.registered",
        severity=Severity.INFO,
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
        space="tennet",
        service="fake_tg",
        identity_id=uuid4(),
        proxy_id=None,
        lease_id=None,
        sequence=1,
        actor="w",
        data={"a": 1},
    )
    body = event.to_dict()
    assert body["space"] == "tennet"
    assert body["severity"] == "info"
    assert "id" not in body


def test_every_event_type_has_documented_data() -> None:
    """C4.3: у каждого типа каталога описан состав `data`; лишних типов в таблице нет."""
    from tests.event_data_contract import documented

    assert set(documented()) == set(CATALOG)
