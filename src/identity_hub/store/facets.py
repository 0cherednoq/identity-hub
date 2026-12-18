"""Разбиение условий поиска для подсчёта по блокам."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from identity_hub.domain.query import REGION_KEYS
from identity_hub.enums import AccountStatus, ProxyStatus
from identity_hub.errors import ValidationFailed
from identity_hub.store.base import SearchFilter

REGION_COLUMNS = {
    "lifecycle": "lifecycle",
    "standing": "standing",
    "auth": "auth_state",
    "availability": "availability",
}


@dataclass(frozen=True)
class _Block:
    choices: dict[str, SearchFilter]
    fields: tuple[str, ...] = ()
    region: str | None = None

    def split(self, flt: SearchFilter) -> tuple[SearchFilter, SearchFilter]:
        """Общие условия и выбор только этого блока."""
        empty = SearchFilter()
        if self.region is not None:
            regions = dict(flt.regions)
            values = regions.pop(self.region, None)
            return replace(flt, regions=regions), replace(
                empty, regions={self.region: values} if values is not None else {}
            )
        return (
            replace(flt, **{field: getattr(empty, field) for field in self.fields}),
            replace(empty, **{field: getattr(flt, field) for field in self.fields}),
        )


def _region_block(name: str, column: str) -> _Block:
    return _Block(
        {value: SearchFilter(regions={column: frozenset({value})}) for value in sorted(REGION_KEYS[name])},
        region=column,
    )


_BLOCKS = {
    **{name: _region_block(name, column) for name, column in REGION_COLUMNS.items()},
    "proxy": _Block(
        {
            "none": SearchFilter(has_proxy=False),
            **{status.value: SearchFilter(proxy_status=frozenset({status})) for status in ProxyStatus},
        },
        fields=("has_proxy", "proxy_status"),
    ),
    "leased": _Block(
        {"yes": SearchFilter(leased=True), "no": SearchFilter(leased=False)}, fields=("leased",)
    ),
    "has_override": _Block(
        {"yes": SearchFilter(has_override=True), "no": SearchFilter(has_override=False)},
        fields=("has_override",),
    ),
    "proxy_country": _Block({}, fields=("proxy_country",)),
    "account_status": _Block(
        {status.value: SearchFilter(account_status=frozenset({status.value})) for status in AccountStatus},
        fields=("account_status",),
    ),
}


FACET_BLOCKS = tuple(_BLOCKS)


@dataclass(frozen=True)
class FacetFilters:
    full: SearchFilter
    common: SearchFilter
    selected: dict[str, SearchFilter]
    choices: dict[str, dict[str, SearchFilter]]

    @property
    def proxy_country_keys(self) -> set[str]:
        """Обязательные значения динамического блока, в том числе с нулевым числом."""
        return {"none", *self.full.proxy_country}

    @classmethod
    def split(cls, flt: SearchFilter, blocks: Sequence[str]) -> FacetFilters:
        common = flt
        selected: dict[str, SearchFilter] = {}
        choices: dict[str, dict[str, SearchFilter]] = {}
        for name in dict.fromkeys(blocks):
            block = _BLOCKS.get(name)
            if block is None:
                raise ValidationFailed(f"неизвестный блок фильтров: {name}")
            common, selected[name] = block.split(common)
            choices[name] = block.choices
        return cls(flt, common, selected, choices)
