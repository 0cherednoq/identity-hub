"""FR-6.6: общий сценарий аренды без лимита держателей для MemoryStore и PostgreSQL (D-140, D-354)."""

from __future__ import annotations

from dataclasses import replace

from identity_hub.enums import Lifecycle
from identity_hub.hub import IdentityHub
from tests.fixtures.api import register
from tests.fixtures.services import FAKE_TG

SHARED_TG = replace(FAKE_TG, name="imap", max_holders=None)


async def check_parallel_shared_leases_keep_writing(hub: IdentityHub) -> None:
    """Параллельные shared-аренды одного аккаунта не вытесняют друг друга через fencing."""
    space = hub.space("shared-parallel", create=True)
    reg = await register(
        space, service=SHARED_TG, external_ref="box", session={"auth_key": "s0"}, lifecycle=Lifecycle.READY
    )
    pool = space.pools.define("mail", service=SHARED_TG)
    first, second = await pool.acquire(), await pool.acquire()
    assert first.identity_id == second.identity_id == reg.identity_id
    assert first.fencing == second.fencing

    async with first.operation("probe"):
        pass
    await first.session()  # при нескольких держателях слот пишется от прочитанной ревизии (D-357)
    await first.save_session({"auth_key": "s1"})
    async with second.operation("probe"):
        pass
    await second.session()
    await second.save_session({"auth_key": "s2"})
    await first.release()
    await second.release()


async def check_shared_rotates_least_recently_leased(hub: IdentityHub) -> None:
    """Выдача shared-аккаунтов идёт по давности последнего захвата, а не всегда один и тот же."""
    space = hub.space("shared-rotation", create=True)
    for ref in ("box-a", "box-b", "box-c"):
        await register(
            space, service=SHARED_TG, external_ref=ref, session={"auth_key": "s"}, lifecycle=Lifecycle.READY
        )
    pool = space.pools.define("mail", service=SHARED_TG)
    seen = []
    for _ in range(3):
        lease = await pool.acquire()
        seen.append(lease.identity_id)
        await lease.release()
    assert len(set(seen)) == 3
    lease = await pool.acquire()
    assert lease.identity_id == seen[0]
    await lease.release()


async def check_idempotency_key_among_many_holders(hub: IdentityHub) -> None:
    """Ключ идемпотентности работает и при нескольких держателях: аренда хранится строкой (D-354)."""
    space = hub.space("shared-key", create=True)
    await register(
        space, service=SHARED_TG, external_ref="box-k", session={"auth_key": "s"}, lifecycle=Lifecycle.READY
    )
    pool = space.pools.define("mail", service=SHARED_TG)
    neighbour = await pool.acquire()
    first = await pool.acquire(idempotency_key="job:1")
    again = await pool.acquire(idempotency_key="job:1")
    assert again.lease_id == first.lease_id != neighbour.lease_id
    await first.release()
    await neighbour.release()
