"""LH5.1: чтение при нескольких держателях — карточка, поиск, ёмкость пула (`D-354`, `D-358`)."""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest
from tests.fixtures.services import FAKE_TG

from identity_hub import IdentityCreate, IdentityHub, SpaceHandle
from identity_hub.read.search import AccountSearchOptions
from identity_hub.read.services import _descriptor

pytestmark = pytest.mark.conformance

MANY = replace(FAKE_TG, name="fake_many_reads", max_holders=None)
PAIR = replace(FAKE_TG, name="fake_pair_reads", max_holders=2)


async def _accounts(hub: IdentityHub, space: SpaceHandle, service: str, count: int = 1) -> list[UUID]:
    for definition in (MANY, PAIR):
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


async def test_card_lists_every_live_lease(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    (identity_id,) = await _accounts(hub_under_test, space, MANY.name)
    parse = space.pools.define("parse", service=MANY.name, holder="parser-1")
    check = space.pools.define("check", service=MANY.name, holder="checker-1", max_holders=1)
    first, second = await parse.acquire(), await check.acquire()

    card = await space.identities.card(identity_id)

    assert [(lease.lease_id, lease.pool, lease.holder, lease.exclusive) for lease in card.leases] == [
        (first.lease_id, "parse", "parser-1", False),
        (second.lease_id, "check", "checker-1", False),
    ]
    assert card.lease == card.leases[0]  # прежнее поле — старейшая живая аренда
    await first.release()
    card = await space.identities.card(identity_id)
    assert [lease.lease_id for lease in card.leases] == [second.lease_id]
    await second.release()
    card = await space.identities.card(identity_id)
    assert card.lease is None and card.leases == ()


async def test_card_of_a_single_holder_service_is_unchanged(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    (identity_id,) = await _accounts(hub_under_test, space, "fake_tg")
    lease = await space.pools.define("solo", service="fake_tg").acquire()

    card = await space.identities.card(identity_id)

    assert card.lease is not None and card.lease.lease_id == lease.lease_id and card.lease.exclusive
    assert card.leases == (card.lease,)
    await lease.release()


async def test_search_counts_holders_without_duplicating_accounts(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    ids = await _accounts(hub_under_test, space, MANY.name, count=2)
    pool = space.pools.define("parse", service=MANY.name)
    leases = [await pool.acquire(among=[ids[0]]) for _ in range(3)]

    page = await space.admin.identity_page(f"service:{MANY.name}")

    assert sorted(item.id for item in page.items) == sorted(ids)  # аккаунт в выдаче один раз
    by_id = {item.id: item for item in page.items}
    busy, idle = by_id[ids[0]], by_id[ids[1]]
    assert busy.lease is not None and busy.lease.holders == 3
    assert idle.lease is None
    leased = await space.admin.identity_page(
        f"service:{MANY.name}", options=AccountSearchOptions(leased=True)
    )
    assert [item.id for item in leased.items] == [ids[0]]
    for lease in leases:
        await lease.release()


async def test_pool_capacity_counts_accounts_that_still_admit_a_holder(
    hub_under_test: IdentityHub, space: SpaceHandle
) -> None:
    ids = await _accounts(hub_under_test, space, PAIR.name, count=2)
    pool = space.pools.define("work", service=PAIR.name)
    checks = space.pools.define("check", service=PAIR.name, max_holders=1)
    assert (await space.admin.pool_capacity(pool)).free == 2

    first = await pool.acquire(among=[ids[0]])
    assert (await space.admin.pool_capacity(pool)).free == 2  # у аккаунта осталось место
    second = await pool.acquire(among=[ids[0]])
    capacity = await space.admin.pool_capacity(pool)
    assert (capacity.eligible, capacity.leased, capacity.free) == (2, 1, 1)  # лимит сервиса выбран

    check = await checks.acquire(among=[ids[1]])
    assert (await space.admin.pool_capacity(checks)).free == 0  # первый полон, второй занят в пуле
    assert (await space.admin.pool_capacity(pool)).free == 1  # чужой пул лимит проверки не трогает
    for lease in (first, second, check):
        await lease.release()
    assert (await space.admin.pool_capacity(checks)).free == 2


def test_service_descriptor_reports_the_limit() -> None:
    assert _descriptor(FAKE_TG, {}).capabilities.max_holders == 1
    assert _descriptor(MANY, {}).capabilities.max_holders is None
    assert _descriptor(PAIR, {}).capabilities.max_holders == 2
    assert not hasattr(_descriptor(FAKE_TG, {}).capabilities, "lease_mode")  # D-363
