"""Выдача закреплённого прокси и восстановление здоровья по результату операции."""

import pytest
from tests.fixtures.api import register

from identity_hub import LeaseUnavailable, ProxyPolicy, ProxyStatus, SpaceHandle

pytestmark = pytest.mark.conformance


@pytest.mark.parametrize("accounting", ["bindings", "allocations"])
async def test_bound_proxy_is_issued_until_disabled(space: SpaceHandle, accounting: str) -> None:
    proxy = await space.proxies.create("http://proxy.example:80", group="g")
    if accounting == "allocations":
        await space.proxies.configure_group("g", capacity_accounting=accounting, actor="test", reason="учёт")
    assert proxy.checked_at is None
    identity = await register(
        space, service="fake_tg", external_ref="a", lifecycle="ready", session={"auth_key": "k"}
    )
    pool = space.pools.define("p", service="fake_tg", proxy_policy=ProxyPolicy(group="g"))
    async with pool.lease(among=[identity.identity_id]) as lease:
        assert lease.proxy_id == proxy.id
    assert (await space.proxies.get(proxy.id)).checked_at is not None

    for expected in (ProxyStatus.ALIVE, ProxyStatus.ALIVE, ProxyStatus.QUARANTINED):
        assert await space.proxies.report_failure(proxy.id, actor="test") is expected
    down = await space.proxies.get(proxy.id)
    assert down.down_since is not None
    await space.proxies.override(proxy.id, ProxyStatus.DEAD, reason="проверено", actor="test")
    assert (await space.proxies.get(proxy.id)).down_since == down.down_since

    newcomer = await register(
        space, service="fake_tg", external_ref="b", lifecycle="ready", session={"auth_key": "k"}
    )
    with pytest.raises(LeaseUnavailable):
        await pool.acquire(among=[newcomer.identity_id])

    async with pool.lease(among=[identity.identity_id]) as lease:
        assert lease.proxy_id == proxy.id
        async with lease.operation("probe"):
            pass

        recovered = await space.proxies.get(proxy.id)
        assert (recovered.status, recovered.error_score, recovered.down_since, recovered.next_check_at) == (
            ProxyStatus.ALIVE,
            0,
            None,
            None,
        )
        async with lease.operation("probe"):
            pass
        assert (await space.proxies.get(proxy.id)).checked_at == recovered.checked_at

    await space.proxies.create("http://spare.example:80", group="g")
    await space.proxies.disable(proxy.id, reason="выключен", actor="test")
    with pytest.raises(LeaseUnavailable):
        await pool.acquire(among=[identity.identity_id])
