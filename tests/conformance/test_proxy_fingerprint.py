"""IMP-04 / R2-S16 (I1.4a): отпечаток прокси — HMAC кольца ключей, ротация и пересчёт (D-207)."""

from __future__ import annotations

import hashlib
from uuid import UUID

import pytest

from identity_hub import AlreadyExists, IdentityHub, SpaceHandle

pytestmark = [pytest.mark.conformance]

URL = "socks5://alice:pass@10.0.0.1:1080"


async def _stored(space: SpaceHandle, proxy_id: UUID) -> str:
    async with space._tx(own=True) as tx:
        row = await tx.get_proxy(proxy_id)
    assert row is not None
    return row.fingerprint


async def test_fingerprint_uses_canonical_sha256(space: SpaceHandle) -> None:
    proxy = await space.proxies.create(URL, group="res")

    fingerprint = await _stored(space, proxy.id)

    assert fingerprint == hashlib.sha256(b"proxy:v1|socks5|10.0.0.1|1080|alice").hexdigest()
    again, created = await space.proxies.ensure(URL, group="res")
    assert (again.id, created) == (proxy.id, False)
    other, created = await space.proxies.ensure("socks5://bob:pass@10.0.0.1:1080", group="res")
    assert created and other.id != proxy.id
    with pytest.raises(AlreadyExists):
        await space.proxies.replace_credentials(other.id, username="alice", password="x", actor="ops")


async def test_fingerprint_not_in_events_or_repr(hub_under_test: IdentityHub, space: SpaceHandle) -> None:
    proxy = await space.proxies.create(URL, group="res")
    await space.proxies.replace_credentials(proxy.id, username="carol", password="p", actor="ops")
    fingerprint = await _stored(space, proxy.id)

    page = await space.admin.event_page(limit=50)
    assert all(fingerprint not in repr(item) for item in page.items)
    async with space._tx(own=True) as tx:
        row = await tx.get_proxy(proxy.id)
    assert fingerprint not in repr(await space.proxies.get(proxy.id))
    assert row is not None and "carol" not in repr(row)
