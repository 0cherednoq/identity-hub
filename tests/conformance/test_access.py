"""Чтение страницы и карточки доступов на обоих хранилищах."""

from dataclasses import replace
from datetime import timedelta
from random import Random
from uuid import uuid4

import pytest
from tests.fixtures.services import FAKE_TG

from identity_hub import (
    ApiKey,
    BrowserSession,
    Cookie,
    Cookies,
    IdentityCreate,
    IdentityHub,
    Service,
    SpaceHandle,
    ValidationFailed,
)
from identity_hub.domain.credentials import is_login_candidate

pytestmark = pytest.mark.conformance


def test_service_access_fields_must_exist() -> None:
    with pytest.raises(ValidationFailed, match="login_field"):
        Service(name="bad", title="Bad", login_field="missing")
    with pytest.raises(ValidationFailed, match="password_field"):
        replace(FAKE_TG, password_field="missing")


async def test_access_page_and_detail(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    service = replace(
        FAKE_TG,
        name="access",
        session=BrowserSession,
        login_field="phone",
        password_field="password",
        credential_kinds={"api_key": ApiKey},
    )
    hub_under_test.register_service(service)
    await hub_under_test.start()
    identity = await space.identities.create(
        IdentityCreate(
            service=service,
            external_ref="a",
            credentials={"phone": "a", "password": "first"},
            session={"cookies": [{"name": "sid", "value": "cookie", "domain": "site.test"}]},
        ),
        actor="test",
    )
    identity_id = identity.id
    await space.secrets.put_credential(
        identity_id, "default", {"phone": "b", "password": "winner"}, name="checked", actor="test"
    )
    await space.secrets.verify_credential(identity_id, name="checked", actor="test")
    await space.secrets.put_credential(identity_id, "api_key", {"key": "value"}, actor="test")
    await space.secrets.verify_credential(identity_id, "api_key", actor="test")
    await space.secrets.put_credential(identity_id, "default", {"phone": "c"}, name="revoked", actor="test")
    await space.secrets.revoke_credential(identity_id, "default", "revoked", actor="test")
    other = await space.identities.create(IdentityCreate(service=service, external_ref="empty"), actor="test")
    page = await space.secrets.access_page([identity_id, other.id, uuid4(), identity_id])
    assert set(page) == {identity_id, other.id}
    summary = page[identity_id]
    assert (summary.login, summary.password, summary.credential_count) == ("b", "winner", 3)
    assert summary.credential and summary.credential.record.name == "checked"
    assert summary.credential.state == "valid"
    assert page[other.id].credential is None and page[other.id].credential_count == 0
    (session,) = summary.sessions
    assert (session.slot, session.state, session.cookie_count) == ("default", "unverified", 1)
    assert "cookie" not in repr(session).replace("cookie_count", "")
    assert "winner" not in repr(summary)

    await space.secrets.replace_session(identity_id, BrowserSession(), actor="test", mode="replace")
    detail = await space.secrets.access(identity_id)
    assert {(c.record.name, c.record.kind, c.state) for c in detail.credentials} == {
        ("default", "default", "unverified"),
        ("checked", "default", "valid"),
        ("default", "api_key", "valid"),
        ("revoked", "default", "disabled"),
    }
    assert [(s.state, len(s.value["cookies"])) for s in detail.sessions] == [
        ("disabled", 1),
        ("unverified", 0),
    ]
    assert detail.sessions[0].value["cookies"][0]["value"] == "cookie"
    assert not await space.secrets.access_page([])
    with pytest.raises(ValidationFailed, match="500"):
        await space.secrets.access_page([uuid4() for _ in range(501)])
    foreign = hub_under_test.space("foreign-access", create=True)
    assert not await foreign.secrets.access_page([identity_id])


async def test_access_page_counts_two_cookies_in_saved_browser_session(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    service = replace(FAKE_TG, name="cookie_access", session=BrowserSession)
    hub_under_test.register_service(service)
    await hub_under_test.start()
    identity = await space.identities.create(IdentityCreate(service=service, external_ref="a"), actor="test")
    session = BrowserSession(
        cookies=Cookies(
            [
                Cookie(name="sid", value="session-token", domain="site.test"),
                Cookie(name="csrf", value="csrf-token", domain="site.test"),
            ]
        )
    )
    await space.secrets.replace_session(identity.id, session, actor="test", mode="replace")

    page = await space.secrets.access_page([identity.id])
    (summary,) = page[identity.id].sessions
    assert summary.slot == "default"
    assert summary.cookie_count == 2


async def test_page_ranking_matches_login_candidate_on_random_data(space: SpaceHandle) -> None:
    rng = Random(366)
    expected = {}
    async with space._tx(own=True) as tx:
        now = await tx.now()
    for account in range(18):
        identity = await space.identities.create(
            IdentityCreate(service=FAKE_TG, external_ref=f"a{account}"), actor="test"
        )
        records = []
        for n in range(rng.randrange(1, 9)):
            name = "default" if n == 0 else f"p{n}"
            state = rng.choice(("valid", "unverified", "rejected", "expired", "disabled", "revoked"))
            row = await space.secrets.put_credential(
                identity.id,
                "default",
                {"phone": name},
                name=name,
                actor="test",
                expires_at=now - timedelta(days=1) if state == "expired" else None,
            )
            if state == "valid":
                row = await space.secrets.verify_credential(identity.id, name=name, actor="test")
            elif state == "rejected":
                row = await space.secrets.reject_credential(identity.id, name=name, actor="test", code="bad")
            elif state == "disabled":
                await space.secrets.disable_credential(identity.id, "default", name, actor="test")
                row = replace(row, lifecycle="disabled")
            elif state == "revoked":
                await space.secrets.revoke_credential(identity.id, "default", name, actor="test")
                continue
            assert row is not None
            usable = is_login_candidate(row.lifecycle, row.expires_at, row.last_rejected_at, now)
            priority = 2 if not usable else int(row.last_verified_at is None)
            records.append((priority, name != "default", row.created_at, row.id))
        expected[identity.id] = (len(records), min(records)[-1] if records else None)

    page = await space.secrets.access_page(list(expected))
    assert {
        identity_id: (summary.credential_count, summary.credential.record.id if summary.credential else None)
        for identity_id, summary in page.items()
    } == expected
