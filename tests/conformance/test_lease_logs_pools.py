"""BN6.4: журнал воркера по аренде и список пулов по арендам для «Обзора»."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from identity_hub import IdentityCreate, IdentityHub, SpaceHandle, ValidationFailed

pytestmark = pytest.mark.conformance


async def _ready(space: SpaceHandle, count: int) -> None:
    await space.identities.create_many(
        [
            IdentityCreate(
                service="fake_tg", external_ref=f"+{n}", lifecycle="ready", session={"auth_key": "k"}
            )
            for n in range(count)
        ],
        actor="test",
    )


async def _write_logs(space: SpaceHandle, lease_id: UUID, identity_id: UUID, start: datetime) -> None:
    levels = [logging.INFO, logging.WARNING, logging.ERROR, logging.WARNING]
    rows: list[dict[str, Any]] = [
        {
            "lease_id": lease_id,
            "identity_id": identity_id,
            "ts": start + timedelta(seconds=n),
            "level": level,
            "message": f"запись {n}",
            "fields": {"step": n},
        }
        for n, level in enumerate(levels)
    ]
    async with space._tx(own=True) as tx:
        await tx.insert_lease_logs(rows)


async def test_lease_logs_page_with_cursor_level_and_time(space: SpaceHandle) -> None:
    await _ready(space, 1)
    lease = await space.pools.define("work", service="fake_tg").acquire()
    async with space._tx(own=True) as tx:
        start = await tx.now()
    await _write_logs(space, lease.lease_id, lease.identity_id, start)

    first = await space.admin.lease_logs(lease.lease_id, limit=3)
    assert [item.message for item in first.items] == ["запись 0", "запись 1", "запись 2"]
    assert first.items[0].level_name == "INFO" and first.items[0].fields == {"step": 0}
    assert first.items[0].identity_id == lease.identity_id
    assert first.next_after == first.items[-1].id
    rest = await space.admin.lease_logs(lease.lease_id, limit=3, after=first.next_after)
    assert [item.message for item in rest.items] == ["запись 3"] and rest.next_after is None

    warnings = await space.admin.lease_logs(lease.lease_id, min_level=logging.WARNING)
    assert [item.message for item in warnings.items] == ["запись 1", "запись 2", "запись 3"]
    window = await space.admin.lease_logs(
        lease.lease_id, since=start + timedelta(seconds=1), until=start + timedelta(seconds=3)
    )
    assert [item.message for item in window.items] == ["запись 1", "запись 2"]
    assert (await space.admin.lease_logs(uuid4())).items == ()
    await lease.release()


async def test_lease_logs_of_other_space_are_hidden(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    await _ready(space, 1)
    lease = await space.pools.define("work", service="fake_tg").acquire()
    async with space._tx(own=True) as tx:
        start = await tx.now()
    await _write_logs(space, lease.lease_id, lease.identity_id, start)
    other = await hub_under_test.spaces.create(f"o-{uuid4().hex[:8]}")

    page = await other.admin.lease_logs(lease.lease_id)

    assert page.items == () and page.next_after is None
    assert len((await space.admin.lease_logs(lease.lease_id)).items) == 4
    await lease.release()


@pytest.mark.parametrize(
    "options",
    [
        {"limit": 0},
        {"limit": 201},
        {"after": -1},
        {"min_level": -1},
        {"since": datetime(2026, 1, 1)},
        {
            "since": datetime.fromisoformat("2026-01-02T00:00:00+00:00"),
            "until": datetime.fromisoformat("2026-01-01T00:00:00+00:00"),
        },
    ],
)
async def test_lease_logs_reject_bad_arguments(space: SpaceHandle, options: dict[str, Any]) -> None:
    with pytest.raises(ValidationFailed):
        await space.admin.lease_logs(uuid4(), **options)


async def test_pool_activity_lists_pools_seen_in_leases(space: SpaceHandle) -> None:
    await _ready(space, 3)
    alpha = space.pools.define("alpha", service="fake_tg")
    beta = space.pools.define("beta", service="fake_tg")
    done = await alpha.acquire()
    await done.release()
    held = await alpha.acquire()
    other = await beta.acquire()
    await other.release()

    activity = await space.admin.pool_activity()

    assert activity.since == activity.generated_at - timedelta(days=7)
    assert [(item.pool, item.service, item.active, item.acquired) for item in activity.pools] == [
        ("alpha", "fake_tg", 1, 2),
        ("beta", "fake_tg", 0, 1),
    ]
    assert activity.pools[0].last_acquired_at >= activity.pools[1].last_acquired_at - timedelta(seconds=5)
    assert activity.pools[0].last_acquired_at <= activity.generated_at

    # период, начавшийся после всех взятий: закрытые аренды не видны, открытая видна без взятий
    async with space._tx(own=True) as tx:
        later = await tx.now() + timedelta(hours=1)
        rows = await tx.lease_pool_rows(later)
    assert [(row.pool, row.active, row.acquired) for row in rows] == [("alpha", 1, 0)]
    await held.release()


async def test_pool_activity_is_empty_without_leases_and_checks_period(space: SpaceHandle) -> None:
    assert (await space.admin.pool_activity(period=timedelta(hours=1))).pools == ()
    for period in (timedelta(0), timedelta(days=367), 7):
        with pytest.raises(ValidationFailed):
            await space.admin.pool_activity(period=period)  # type: ignore[arg-type]
