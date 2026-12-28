"""Условия по прокси, проверкам доступов и дате потери входа."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from identity_hub import AuthState, IdentityCreate, ProxyStatus, SpaceHandle, ValidationFailed
from identity_hub.clock import FakeClock
from identity_hub.postgres.store import PgTx
from identity_hub.read.search import AccountSearchOptions

pytestmark = pytest.mark.conformance


async def _account(space: SpaceHandle, ref: str, *, auth: AuthState = AuthState.NO_SESSION) -> UUID:
    row = await space.identities.create(
        IdentityCreate(
            service="fake_tg",
            external_ref=ref,
            credentials={"phone": "+123", "password": "p"},
            session={"auth_key": "k"},
            auth=auth,
        ),
        actor="test",
    )
    return row.id


async def _matches(space: SpaceHandle, options: AccountSearchOptions) -> set[UUID]:
    page = await space.admin.identity_page(options=options)
    return {row.id for row in page.items}


async def test_assigned_proxy_and_status(space: SpaceHandle) -> None:
    alive, dead, unassigned = [await _account(space, ref) for ref in ("alive", "dead", "unassigned")]
    first = await space.proxies.create("http://10.0.0.1:80", group="res")
    second = await space.proxies.create("http://10.0.0.2:80", group="res")
    async with space._tx() as tx:
        await tx.bind_proxy(alive, first.id, None)
        await tx.bind_proxy(dead, second.id, None)
    await space.proxies.override(second.id, ProxyStatus.DEAD, reason="тест", actor="test")

    assert await _matches(space, AccountSearchOptions(has_proxy=True)) == {alive, dead}
    assert await _matches(space, AccountSearchOptions(has_proxy=False)) == {unassigned}
    assert await _matches(space, AccountSearchOptions(proxy_status=frozenset({"dead"}))) == {dead}
    assert await _matches(
        space, AccountSearchOptions(proxy_status=frozenset({"dead", "alive"}), proxy="10.0.0.1")
    ) == {alive}


async def test_rejected_credentials_follow_access_state(space: SpaceHandle) -> None:
    rejected, disabled, revoked, expired, unchecked = [
        await _account(space, ref) for ref in ("rejected", "disabled", "revoked", "expired", "unchecked")
    ]
    async with space._tx() as tx:
        now = await tx.now()
        await tx.put_credential(expired, "default", "default", {}, expires_at=now)
        for account in (rejected, disabled, revoked, expired):
            assert await tx.mark_credential_validity(account, "default", "default", rejected=True)
        await tx.set_credential_lifecycle(disabled, "default", "default", "disabled")
        await tx.set_credential_lifecycle(revoked, "default", "default", "revoked")

    assert await _matches(space, AccountSearchOptions(credentials_rejected=True)) == {rejected}
    assert await _matches(space, AccountSearchOptions(credentials_rejected=False)) == {
        disabled,
        revoked,
        expired,
        unchecked,
    }


async def test_verification_buckets_use_latest_non_revoked_access(
    space: SpaceHandle, monkeypatch: pytest.MonkeyPatch
) -> None:
    password, session, revoked = [await _account(space, ref) for ref in ("password", "session", "revoked")]
    async with space._tx() as tx:
        first = await tx.now()
        for account in (password, session, revoked):
            assert await tx.mark_credential_validity(account, "default", "default", rejected=False)
        await tx.set_credential_lifecycle(revoked, "default", "default", "revoked")
        assert await tx.mark_session_validity(revoked, "default", rejected=False)
        assert await tx.revoke_session(revoked, "default")
    clock = space.hub.clock
    if isinstance(clock, FakeClock):
        clock.advance(1)
    async with space._tx() as tx:
        latest = await tx.now()
        assert await tx.mark_session_validity(session, "default", rejected=False)
        # Отключённая запись всё ещё учитывается по дате успешной проверки.
        await tx.set_credential_lifecycle(password, "default", "default", "disabled")

    async def database_now(tx: PgTx) -> datetime:
        return now

    monkeypatch.setattr(PgTx, "now", database_now)
    for now, day, week, older in (
        (first + timedelta(days=1), {password, session}, set(), set()),
        (latest + timedelta(days=1), {session}, {password}, set()),
        (latest + timedelta(days=7), set(), {session}, {password}),
        (latest + timedelta(days=7, seconds=1), set(), set(), {password, session}),
    ):
        if isinstance(clock, FakeClock):
            clock.advance(now - clock.now())
        for bucket, expected in (("day", day), ("week", week), ("older", older), ("never", {revoked})):
            assert await _matches(space, AccountSearchOptions(verified=frozenset({bucket}))) == expected
    assert await _matches(space, AccountSearchOptions(verified=frozenset({"older", "never"}))) == {
        password,
        session,
        revoked,
    }


async def test_auth_loss_uses_current_region_and_half_open_range(space: SpaceHandle) -> None:
    older = await _account(space, "older")
    recent = await _account(space, "recent")
    signed_in = await _account(space, "signed-in", auth=AuthState.AUTHENTICATED)
    async with space._tx() as tx:
        start = await tx.now()
        end = start + timedelta(hours=1)
        for account, changed in ((older, start - timedelta(seconds=1)), (recent, start), (signed_in, start)):
            state = await tx.load_region(account, "auth", "default")
            assert state is not None
            assert await tx.save_region(
                account,
                "auth",
                "default",
                state,
                replace(state, changed_at=changed, version=state.version + 1),
            )
    assert await _matches(space, AccountSearchOptions(auth_lost_from=start, auth_lost_to=end)) == {recent}
    assert await _matches(space, AccountSearchOptions(auth_lost_to=start)) == {older}
    assert await _matches(space, AccountSearchOptions(auth_lost_from=start)) == {recent}


@pytest.mark.parametrize(
    "options",
    [
        AccountSearchOptions(proxy_status=frozenset({"unknown"})),
        AccountSearchOptions(verified=frozenset({"month"})),
    ],
)
async def test_unknown_filter_values(space: SpaceHandle, options: AccountSearchOptions) -> None:
    with pytest.raises(ValidationFailed):
        await space.admin.identity_page(options=options)
