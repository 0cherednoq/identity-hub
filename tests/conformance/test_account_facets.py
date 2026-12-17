"""Счётчики блоков совпадают с перебором и выборкой аккаунтов."""

from __future__ import annotations

from datetime import timedelta
from random import Random
from uuid import uuid4

import pytest

from identity_hub import AccountFacets, AuthState, Availability, Lifecycle, ProxyStatus, SpaceHandle, Standing
from identity_hub.domain.query import SearchQuery
from identity_hub.domain.regions import RegionState
from identity_hub.errors import ValidationFailed
from identity_hub.read.search import AccountSearchOptions
from identity_hub.store.base import NewIdentity, NewIdentityRows

pytestmark = pytest.mark.conformance

_REGIONS = ("lifecycle", "standing", "auth", "availability")
_VALUES = {
    "lifecycle": tuple(item.value for item in Lifecycle),
    "standing": tuple(item.value for item in Standing),
    "auth": tuple(item.value for item in AuthState),
    "availability": tuple(item.value for item in Availability),
    "proxy": ("none", *(item.value for item in ProxyStatus)),
    "leased": ("yes", "no"),
    "has_override": ("yes", "no"),
}


def _row(index: int, values: dict[str, str], tag: str) -> NewIdentity:
    return NewIdentity(
        id=uuid4(),
        service="fake_tg",
        external_ref=f"facet-{index}",
        lifecycle=values["lifecycle"],
        standing=values["standing"],
        auth_state=values["auth"],
        tags=[tag],
        attributes={},
        profile={},
        labels={},
        note=None,
        search_text=f"facet-{index}",
    )


async def _seed(space: SpaceHandle, rng: Random) -> list[dict[str, str]]:
    proxies = {}
    for index, status in enumerate(ProxyStatus, 1):
        proxy = await space.proxies.create(f"http://10.0.0.{index}:80", group="res", max_identities=50)
        await space.proxies.override(proxy.id, status, reason="тест", actor="test")
        proxies[status.value] = proxy.id

    data = []
    async with space._tx() as tx:
        now = await tx.now()
        for index in range(42):
            values = {name: rng.choice(choices) for name, choices in _VALUES.items()}
            values["tag"] = rng.choice(("wanted", "wanted", "other"))
            data.append(values)
            row = _row(index, values, values["tag"])
            assert await tx.insert_identity(row)
            assert await tx.update_identity(row.id, {"availability": values["availability"]})
            if values["has_override"] == "yes":
                override = RegionState(values["standing"], now, pinned_until=now + timedelta(hours=1))
                assert await tx.save_region(row.id, "standing", "default", None, override)
            if values["proxy"] != "none":
                await tx.bind_proxy(row.id, proxies[values["proxy"]], None)
            if values["leased"] == "yes":
                identity = await tx.get_identity(row.id)
                assert identity is not None
                await tx.acquire_lease(
                    identity, pool="test", holder="test", ttl_seconds=3600, idempotency_key=None
                )
    return data


def _query_and_options(
    selected: dict[str, frozenset[str]], tag: str
) -> tuple[SearchQuery, AccountSearchOptions]:
    regions = {name: selected[name] for name in _REGIONS if name in selected}
    proxy = selected.get("proxy", frozenset())
    leased = selected.get("leased")
    override = selected.get("has_override")
    return SearchQuery(regions=regions, tags=frozenset({tag}) if tag else frozenset()), AccountSearchOptions(
        has_proxy=False if "none" in proxy else None,
        proxy_status=proxy - {"none"},
        leased=None if leased is None else "yes" in leased,
        has_override=None if override is None else "yes" in override,
        verified=frozenset({"never"}),
    )


async def test_facets_match_reference_counts_and_account_page(space: SpaceHandle) -> None:
    rng = Random(20261217)
    data = await _seed(space, rng)
    all_blocks = tuple(_VALUES)
    cases: list[tuple[dict[str, frozenset[str]], str, tuple[str, ...]]] = [
        ({}, "", all_blocks),
        ({"proxy": frozenset({"alive", "none"}), "leased": frozenset({"no"})}, "", all_blocks),
        # Выбранное значение с нулём остаётся в результате.
        ({"auth": frozenset({"authenticated"})}, "missing", ("auth",)),
    ]
    for _ in range(6):
        selected = {
            name: frozenset(rng.sample(_VALUES[name], rng.randint(1, min(2, len(_VALUES[name])))))
            for name in rng.sample(all_blocks, rng.randint(1, 4))
        }
        for name in ("leased", "has_override"):
            if len(selected.get(name, ())) == 2:
                del selected[name]
        cases.append((selected, rng.choice(("", "wanted", "other")), tuple(rng.sample(all_blocks, 3))))

    for selected, tag, blocks in cases:
        query, options = _query_and_options(selected, tag)
        facets = await space.admin.account_facets(query, options=options, blocks=blocks)
        assert facets.blocks is not None and not facets.timed_out
        assert set(facets.blocks) == set(blocks)

        def reference(wanted: dict[str, frozenset[str]], tag: str) -> int:
            return sum(
                (not tag or row["tag"] == tag) and all(row[name] in values for name, values in wanted.items())
                for row in data
            )

        page = await space.admin.account_page(query, options=options, limit=1)
        assert facets.total == page.total == reference(selected, tag)
        for name, counts in facets.blocks.items():
            assert set(counts) == set(_VALUES[name])
            for value, count in counts.items():
                wanted = selected | {name: frozenset({value})}
                filtered_query, filtered_options = _query_and_options(wanted, tag)
                page = await space.admin.account_page(filtered_query, options=filtered_options, limit=1)
                assert count == page.total == reference(wanted, tag), (selected, tag, name, value)


async def test_empty_blocks_and_page_return_exact_total_above_1000(space: SpaceHandle) -> None:
    values = {"lifecycle": "ready", "standing": "good", "auth": "authenticated"}
    async with space._tx() as tx:
        await tx.insert_identities([NewIdentityRows(_row(i, values, "many")) for i in range(1002)])
    page = await space.admin.account_page("tag:many auth:authenticated", limit=1)
    assert page.total == 1002
    assert await space.admin.account_facets("tag:many", blocks=[]) == AccountFacets(1002, {}, False)
    counts = await space.admin.account_facets("tag:many", blocks=["auth"])
    assert counts.blocks is not None and counts.blocks["auth"]["authenticated"] == page.total


async def test_unknown_facet_block(space: SpaceHandle) -> None:
    with pytest.raises(ValidationFailed, match="unknown"):
        await space.admin.account_facets(blocks=["auth", "unknown"])
