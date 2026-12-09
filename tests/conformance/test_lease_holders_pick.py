"""LH1.3: лимит держателей сервиса в выборе кандидата и в захвате пула (`D-354`, `D-360`)."""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest
from tests.fixtures.services import FAKE_TG

from identity_hub import IdentityCreate, IdentityHub, SpaceHandle
from identity_hub.enums import LeaseUnavailableReason
from identity_hub.errors import LeaseUnavailable, ValidationFailed

pytestmark = pytest.mark.conformance

UNLIMITED = replace(FAKE_TG, name="fake_unlimited", max_holders=None)
PAIR = replace(FAKE_TG, name="fake_pair", max_holders=2)


async def _accounts(hub: IdentityHub, space: SpaceHandle, service: str, count: int = 1) -> list[UUID]:
    for definition in (UNLIMITED, PAIR):
        hub.register_service(definition)
    await hub.start()  # строки сервисов в БД
    await space.identities.create_many(
        [
            IdentityCreate(
                service=service, external_ref=f"box-{n}", lifecycle="ready", session={"auth_key": "k"}
            )
            for n in range(count)
        ],
        actor="test",
    )
    return [item.id for item in (await space.identities.list()).items]


def test_limit_is_kept_by_copies() -> None:
    assert FAKE_TG.max_holders == 1
    assert replace(UNLIMITED, name="c").max_holders is None  # копия сохраняет лимит
    assert replace(PAIR, name="d").max_holders == 2


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_limit_must_be_a_positive_integer_or_none(limit: object) -> None:
    with pytest.raises(ValidationFailed, match="max_holders"):
        replace(FAKE_TG, name="bad", max_holders=limit)  # type: ignore[arg-type]


async def test_pool_reports_whether_the_service_is_exclusive(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    await _accounts(hub_under_test, space, UNLIMITED.name)
    assert space.pools.define("solo", service="fake_tg").exclusive
    assert not space.pools.define("many", service=UNLIMITED.name).exclusive
    assert not space.pools.define("pair", service=PAIR.name).exclusive


async def test_unlimited_service_gives_the_same_account_to_every_holder(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    (identity_id,) = await _accounts(hub_under_test, space, UNLIMITED.name)
    pool = space.pools.define("mail", service=UNLIMITED.name)

    leases = [await pool.acquire() for _ in range(4)]

    assert {lease.identity_id for lease in leases} == {identity_id}
    assert len({lease.lease_id for lease in leases}) == 4
    assert not any(lease.exclusive for lease in leases)
    for lease in leases:
        await lease.release()


async def test_limited_service_refuses_the_holder_over_the_limit(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    (identity_id,) = await _accounts(hub_under_test, space, PAIR.name)
    pool = space.pools.define("mail", service=PAIR.name)
    first, second = await pool.acquire(), await pool.acquire()
    assert first.identity_id == second.identity_id == identity_id

    with pytest.raises(LeaseUnavailable) as refused:
        await pool.acquire()
    assert refused.value.reason is LeaseUnavailableReason.BUSY

    await first.release()
    third = await pool.acquire()  # место освободилось
    assert third.identity_id == identity_id
    await second.release()
    await third.release()


async def test_full_account_is_skipped_for_the_next_one(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    ids = set(await _accounts(hub_under_test, space, PAIR.name, count=2))
    pool = space.pools.define("mail", service=PAIR.name)

    leases = [await pool.acquire() for _ in range(4)]

    by_account = {identity_id: 0 for identity_id in ids}
    for lease in leases:
        by_account[lease.identity_id] += 1
    assert by_account == dict.fromkeys(ids, 2)  # по два держателя на аккаунт, не больше
    with pytest.raises(LeaseUnavailable):
        await pool.acquire()
    for lease in leases:
        await lease.release()


async def test_limit_lifted_on_the_fly_does_not_join_an_exclusive_lease(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    """`LH-R05`, `LH-I9`: класс аренды зафиксирован в строке, смена лимита её не меняет."""
    switching = replace(FAKE_TG, name="fake_switching")
    hub_under_test.register_service(switching)
    await hub_under_test.start()
    await space.identities.create(
        IdentityCreate(
            service=switching.name, external_ref="box", lifecycle="ready", session={"auth_key": "k"}
        ),
        actor="test",
    )
    sole = await space.pools.define("before", service=switching.name).acquire()
    assert sole.exclusive

    # новый запуск процесса с другим лимитом сервиса
    hub_under_test._services[switching.name] = replace(switching, max_holders=None)
    lifted = space.pools.define("after", service=switching.name)
    with pytest.raises(LeaseUnavailable) as refused:
        await lifted.acquire()
    assert refused.value.reason is LeaseUnavailableReason.BUSY

    await sole.release()
    joined = await lifted.acquire()
    assert not joined.exclusive
    await joined.release()
