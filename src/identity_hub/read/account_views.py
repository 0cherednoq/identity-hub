"""Колонки и фильтры списка аккаунтов."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, replace
from typing import Any

from identity_hub.domain.fields import FieldInfo
from identity_hub.domain.query import REGION_KEYS
from identity_hub.errors import ValidationFailed
from identity_hub.read.search import ACCOUNT_SORT_FIELDS, AccountListItem
from identity_hub.service import Service
from identity_hub.store.facets import FACET_BLOCKS

_SYSTEM_FILTERS = {
    *REGION_KEYS,
    "service",
    "tags",
    "eligible",
    "lease",
    "proxy",
    "verification_tier",
    "has_override",
    "created_at",
    "last_leased_at",
    "last_synced_at",
    "requirements",
}
_EXTRA_SORTS = {"lease": "leased", "last_synced_at": "synced_at"}
_SYSTEM_COLUMNS = (
    *(field.name for field in fields(AccountListItem) if field.name != "verification_tier_rank"),
    "access",
)
_DEFAULT_COLUMNS = ("external_ref", "lifecycle", "standing", "auth", "availability")
_EXTRA_BLOCKS = (
    "credentials_rejected",
    "attention",
    "credential_unverified",
    "session_unverified",
    "verified",
    "created_at",
    "standing_changed_at",
    "last_leased_at",
    "auth_lost_at",
    "synced_at",
    "eligible",
    "requirement",
    "factor",
    "factor_state",
    "tier",
    "linked",
)


@dataclass(frozen=True, slots=True)
class AccountViewOptions:
    """Возможности списка и исходный вид для сервиса."""

    columns: tuple[FieldInfo, ...]
    blocks: dict[str, bool]
    default_columns: tuple[str, ...]
    default_blocks: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AccountProjectionPage:
    """Страница с выбранными колонками. В access находится сводка доступов."""

    rows: tuple[dict[str, Any], ...]
    next_cursor: str | None
    total: int | None


def _column_catalog(service: Service) -> tuple[FieldInfo, ...]:
    catalog = service.fields
    system = tuple(
        replace(
            catalog[key] if key in catalog else FieldInfo(key, "system", None, (key,), "object", key),
            sortable=key in ACCOUNT_SORT_FIELDS or key in _EXTRA_SORTS,
            filterable=key in _SYSTEM_FILTERS,
        )
        for key in _SYSTEM_COLUMNS
    )
    dynamic = tuple(
        replace(
            field,
            sortable=field.sortable
            and field.source == "profile"
            and field.key[8:] in service.filterable_profile,
            filterable=field.filterable
            and field.source == "profile"
            and field.key[8:] in service.filterable_profile,
        )
        for field in catalog.values()
        if field.source in {"profile", "attributes"}
    )
    return system + dynamic


def view_options(service: Service) -> AccountViewOptions:
    columns = _column_catalog(service)
    blocks = dict.fromkeys(FACET_BLOCKS, True) | dict.fromkeys(_EXTRA_BLOCKS, False)
    defaults = tuple(
        block
        for block in blocks
        if (block != "proxy" or service.proxy_policy is not None)
        and (
            block not in {"credential_unverified", "session_unverified", "factor", "factor_state", "tier"}
            or service.verifications
        )
    )
    dynamic = tuple(
        field.key for field in columns if field.source != "system" and field.kind not in {"object", "list"}
    )
    return AccountViewOptions(columns, blocks, (_DEFAULT_COLUMNS + dynamic)[:8], defaults)


def projection_columns(services: Sequence[Service], columns: Sequence[str] | None) -> tuple[str, ...]:
    available = set(_SYSTEM_COLUMNS) | {"id", "revision"}
    for service in services:
        available.update(field.key for field in _column_catalog(service))
    selected = tuple(dict.fromkeys(columns if columns is not None else _DEFAULT_COLUMNS))
    if unknown := set(selected) - available:
        raise ValidationFailed(f"неизвестные колонки: {', '.join(sorted(unknown))}")
    return selected


def sort_column(key: str) -> str:
    if key.startswith("profile."):
        return "profile:" + key[8:]
    return _EXTRA_SORTS.get(key, key)


def project_account(
    item: AccountListItem, service: Service, columns: Sequence[str], access: Any
) -> dict[str, Any]:
    row: dict[str, Any] = {"id": item.id, "revision": item.revision}
    for key in columns:
        if key == "access":
            row[key] = access
        elif "." not in key:
            row[key] = getattr(item, key)
        elif (field := service.fields.get(key)) is None:
            row[key] = None
        else:
            value: Any = getattr(item, field.source)
            for part in field.path:
                value = value.get(part) if isinstance(value, Mapping) else None
            row[key] = value
    return row
