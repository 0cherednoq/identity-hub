"""LH3.1: лимит держателей в пределах пула (`D-358`, план `LEASE-HOLDERS-PLAN.md`, раздел 4.2)."""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest
from tests.fixtures.services import FAKE_TG

from identity_hub import IdentityCreate, IdentityHub, SpaceHandle
from identity_hub.auth import LOGIN_POOL
from identity_hub.enums import LeaseUnavailableReason
from identity_hub.errors import LeaseUnavailable, ValidationFailed
from identity_hub.sync import SYNC_POOL

pytestmark = pytest.mark.conformance

UNLIMITED = replace(FAKE_TG, name="fake_pool_limit", max_holders=None)
PAIR = replace(FAKE_TG, name="fake_pool_pair", max_holders=2)


async def _accounts(hub: IdentityHub, space: SpaceHandle, count: int = 1) -> list[UUID]:
    for service in (UNLIMITED, PAIR):
        hub.register_service(service)
    await hub.start()  # строки сервисов в БД
    await space.identities.create_many(
        [
            IdentityCreate(
                service=UNLIMITED.name, external_ref=f"box-{n}", lifecycle="ready", session={"auth_key": "k"}
            )
            for n in range(count)
        ],
        actor="test",
    )
    return [item.id for item in (await space.identities.list()).items]


async def test_pool_limit_gives_one_check_per_account(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    (identity_id,) = await _accounts(hub_under_test, space)
    checks = space.pools.define("check", service=UNLIMITED.name, max_holders=1)
    first = await checks.acquire()
    assert first.identity_id == identity_id and not first.exclusive

    with pytest.raises(LeaseUnavailable) as refused:
        await checks.acquire()
    assert refused.value.reason is LeaseUnavailableReason.BUSY

    await first.release()
    again = await checks.acquire()  # место в пуле освободилось
    await again.release()


async def test_other_pools_do_not_count(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    """`LH-R04`: лимит считается только по арендам своего пула."""
    (identity_id,) = await _accounts(hub_under_test, space)
    checks = space.pools.define("check", service=UNLIMITED.name, max_holders=1)
    parse = space.pools.define("parse", service=UNLIMITED.name)
    twofa = space.pools.define("two-factor", service=UNLIMITED.name, max_holders=1)

    parsers = [await parse.acquire() for _ in range(3)]
    check, probe = await checks.acquire(), await twofa.acquire()

    assert {lease.identity_id for lease in (*parsers, check, probe)} == {identity_id}
    with pytest.raises(LeaseUnavailable):
        await checks.acquire()
    with pytest.raises(LeaseUnavailable):
        await twofa.acquire()
    more = await parse.acquire()  # занятость пулов проверки парсингу не мешает
    for lease in (*parsers, check, probe, more):
        await lease.release()


async def test_full_account_is_skipped_within_the_pool(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    ids = set(await _accounts(hub_under_test, space, count=2))
    checks = space.pools.define("check", service=UNLIMITED.name, max_holders=1)

    first, second = await checks.acquire(), await checks.acquire()

    assert {first.identity_id, second.identity_id} == ids  # занятый в пуле аккаунт пропущен
    with pytest.raises(LeaseUnavailable):
        await checks.acquire()
    await first.release()
    await second.release()


async def test_pool_limit_of_several_holders(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    await _accounts(hub_under_test, space)
    pool = space.pools.define("workers", service=UNLIMITED.name, max_holders=2)

    leases = [await pool.acquire(), await pool.acquire()]

    with pytest.raises(LeaseUnavailable):
        await pool.acquire()
    for lease in leases:
        await lease.release()


@pytest.mark.parametrize("limit", [0, -1, True, 2.0])
async def test_pool_limit_must_be_a_positive_integer(
    hub_under_test: IdentityHub, space: SpaceHandle, limit: object
) -> None:
    await _accounts(hub_under_test, space)
    with pytest.raises(ValidationFailed, match="max_holders"):
        space.pools.define("bad", service=UNLIMITED.name, max_holders=limit)  # type: ignore[arg-type]


async def test_pool_limit_cannot_exceed_the_service_limit(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    await _accounts(hub_under_test, space)
    with pytest.raises(ValidationFailed, match="лимит сервиса"):
        space.pools.define("wide", service="fake_tg", max_holders=2)
    with pytest.raises(ValidationFailed, match="лимит сервиса"):
        space.pools.define("wide", service=PAIR.name, max_holders=3)
    assert space.pools.define("ok", service=PAIR.name, max_holders=2).max_holders == 2
    assert space.pools.define("solo", service="fake_tg", max_holders=1).max_holders == 1


@pytest.mark.parametrize("name", [LOGIN_POOL, SYNC_POOL])
async def test_internal_pools_admit_one_holder_per_account(
    hub_under_test: IdentityHub, space: SpaceHandle, name: str
) -> None:
    """`D-358`: вход и сверка одного аккаунта не идут параллельно и при лимите сервиса `None`."""
    await _accounts(hub_under_test, space)
    internal = space._pool(name, service=UNLIMITED.name, max_holders=1)
    work = space.pools.define("parse", service=UNLIMITED.name)
    busy_elsewhere = await work.acquire()

    first = await internal.acquire()  # парсер аккаунт не блокирует
    with pytest.raises(LeaseUnavailable) as refused:
        await internal.acquire()
    assert refused.value.reason is LeaseUnavailableReason.BUSY

    await first.release()
    await busy_elsewhere.release()
