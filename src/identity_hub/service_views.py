"""Сохранённый вид списка аккаунтов сервиса: колонки, фильтры, порядок, карточка и виджеты."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from identity_hub.domain.fields import FieldInfo
from identity_hub.errors import ConcurrentModification, ValidationFailed
from identity_hub.read.account_views import column_catalog, view_options

if TYPE_CHECKING:
    from identity_hub.hub import IdentityHub
    from identity_hub.service import Service
    from identity_hub.store.base import ServiceViewRow

__all__ = [
    "VIEW_PARTS",
    "SavedServiceView",
    "SeriesWidget",
    "ServiceView",
    "ServiceViews",
    "TotalWidget",
    "ViewCardBlock",
    "ViewColumn",
    "ViewConfig",
    "ViewFilterTab",
    "ViewPart",
    "ViewSort",
    "ViewSource",
    "ViewWarning",
    "ViewWarningCode",
]

type ViewPart = Literal["columns", "filters", "sort", "card", "widgets"]
type ViewSource = Literal["personal", "shared", "code", "auto"]
type ViewWarningCode = Literal[
    "field_missing", "block_missing", "aggregate_forbidden", "history_missing", "sort_forbidden", "field_new"
]
type _Aggregate = Literal["count", "sum", "avg", "min", "max"]

VIEW_PARTS: tuple[ViewPart, ...] = ("columns", "filters", "sort", "card", "widgets")
_MAX_CONFIG_BYTES = 64 * 1024
_MAX_OWNER = 256
_NUMERIC = frozenset({"integer", "number", "decimal"})
_Key = Annotated[str, Field(min_length=1, max_length=256)]
_Title = Annotated[str, Field(min_length=1, max_length=200)]


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ViewColumn(_Part):
    """Колонка таблицы. `display` — способ показа на экране, `total` — итог под колонкой."""

    field: _Key
    display: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    total: _Aggregate | None = None


class ViewFilterTab(_Part):
    """Вкладка панели фильтров с блоками из `account_view_options`. Без `tab` — без названия."""

    tab: _Title | None = None
    blocks: Annotated[tuple[_Key, ...], Field(max_length=100)]


class ViewSort(_Part):
    """Порядок строк по полю списка."""

    field: _Key
    desc: bool = False


class ViewCardBlock(_Part):
    """Блок карточки аккаунта с полями каталога."""

    title: _Title
    fields: Annotated[tuple[_Key, ...], Field(max_length=200)]


class TotalWidget(_Part):
    """Итог поля по агрегату из `DataField.aggregate`."""

    type: Literal["total"]
    field: _Key
    aggregate: _Aggregate


class SeriesWidget(_Part):
    """Настройка графика клиента за `days` суток. Core хранит конфигурацию без расчёта ряда."""

    type: Literal["series"]
    field: _Key
    mode: Literal["increase", "balance"] = "increase"
    days: int = Field(default=30, strict=True, ge=1, le=366)


type ViewWidget = Annotated[TotalWidget | SeriesWidget, Field(discriminator="type")]


class ViewConfig(_Part):
    """Части вида. None оставляет часть незаданной: её даёт следующий источник."""

    columns: Annotated[tuple[ViewColumn, ...], Field(max_length=200)] | None = None
    filters: Annotated[tuple[ViewFilterTab, ...], Field(max_length=50)] | None = None
    sort: ViewSort | None = None
    card: Annotated[tuple[ViewCardBlock, ...], Field(max_length=50)] | None = None
    widgets: Annotated[tuple[ViewWidget, ...], Field(max_length=50)] | None = None

    @classmethod
    def parse(cls, value: ViewConfig | Mapping[str, Any]) -> ViewConfig:
        """Проверить форму вида без каталога сервиса."""
        if isinstance(value, ViewConfig):
            return value
        try:
            return cls.model_validate(value)
        except ValidationError as exc:
            errors = [f"{'.'.join(map(str, issue['loc']))}: {issue['msg']}" for issue in exc.errors()]
            raise ValidationFailed("неверный вид сервиса", errors) from None

    def to_json(self) -> dict[str, Any]:
        """Заданные части в виде JSON-совместимого словаря."""
        return self.model_dump(mode="json", exclude_none=True)


@dataclass(frozen=True, slots=True)
class SavedServiceView:
    """Сохранённый общий (`owner=None`) или личный вид. Ревизия 0 — вид ещё не сохраняли."""

    service: str
    owner: str | None
    config: ViewConfig
    revision: int = 0
    updated_by: str | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, service: str, owner: str | None, row: ServiceViewRow | None) -> SavedServiceView:
        if row is None:
            return cls(service, owner, ViewConfig())
        # Старый вид читается всегда: каталог сервиса здесь не проверяется.
        config = ViewConfig.model_validate(row.config)
        return cls(service, owner, config, row.revision, row.updated_by, row.updated_at)


@dataclass(frozen=True, slots=True)
class ViewWarning:
    """Расхождение вида с текущим каталогом сервиса.

    `field_missing` — поля больше нет, `block_missing` — блока фильтров больше нет,
    `aggregate_forbidden` — агрегат поля запрещён, `history_missing` — у поля графика нет истории,
    `sort_forbidden` — по полю больше нельзя сортировать,
    `field_new` — поле списка, которого нет в сохранённых колонках.
    """

    part: ViewPart
    code: ViewWarningCode
    key: str
    aggregate: str | None = None


@dataclass(frozen=True, slots=True)
class ServiceView:
    """Итоговый вид: каждая часть от первого источника, где она задана.

    Порядок источников: личный, общий, заданный в коде, автоматический. Записи с исчезнувшими
    полями, блоками и запрещёнными агрегатами убраны и названы в `warnings`. `fields` — записи
    каталога для полей вида и новых полей. `sort=None` — порядок списка по умолчанию.
    """

    service: str
    config: ViewConfig
    sources: Mapping[ViewPart, ViewSource]
    warnings: tuple[ViewWarning, ...]
    fields: tuple[FieldInfo, ...]
    shared: SavedServiceView
    personal: SavedServiceView | None


def validate_view(service: Service[Any, Any], config: ViewConfig) -> None:
    """Проверить поля, блоки и агрегаты вида по текущему каталогу сервиса."""
    issues = [
        f"{warning.part}: {_ISSUES[warning.code]} {warning.key}" for warning in _check(service, config)[1]
    ]
    if issues:
        raise ValidationFailed("; ".join(issues), issues)


_ISSUES: dict[ViewWarningCode, str] = {
    "field_missing": "неизвестное поле",
    "block_missing": "неизвестный блок фильтров",
    "aggregate_forbidden": "агрегат недоступен для поля",
    "history_missing": "у поля нет истории для графика",
    "sort_forbidden": "нельзя сортировать по полю",
    "field_new": "новое поле",
}


def _check(service: Service[Any, Any], config: ViewConfig) -> tuple[ViewConfig, list[ViewWarning]]:
    """Убрать из заданных частей то, чего нет в каталоге, и перечислить убранное."""
    catalog = service.fields
    columns = {field.key: field for field in column_catalog(service)}
    blocks = view_options(service).blocks
    warnings: list[ViewWarning] = []
    changes: dict[str, Any] = {}

    def missing(part: ViewPart, key: str) -> None:
        warnings.append(ViewWarning(part, "field_missing", key))

    def forbidden(part: ViewPart, key: str, aggregate: str) -> None:
        warnings.append(ViewWarning(part, "aggregate_forbidden", key, aggregate))

    if config.columns is not None:
        kept_columns = []
        for column in config.columns:
            if (info := columns.get(column.field)) is None:
                missing("columns", column.field)
                continue
            if column.total is not None and column.total not in info.aggregate:
                forbidden("columns", column.field, column.total)
                column = column.model_copy(update={"total": None})
            kept_columns.append(column)
        changes["columns"] = tuple(kept_columns)
    if config.filters is not None:
        tabs = []
        for tab in config.filters:
            for block in tab.blocks:
                if block not in blocks:
                    warnings.append(ViewWarning("filters", "block_missing", block))
            tabs.append(tab.model_copy(update={"blocks": tuple(b for b in tab.blocks if b in blocks)}))
        changes["filters"] = tuple(tabs)
    if config.sort is not None:
        info = columns.get(config.sort.field)
        if info is None:
            missing("sort", config.sort.field)
        elif not info.sortable:
            warnings.append(ViewWarning("sort", "sort_forbidden", config.sort.field))
        if info is None or not info.sortable:
            changes["sort"] = None
    if config.card is not None:
        cards = []
        for card in config.card:
            for key in card.fields:
                if key not in catalog:
                    missing("card", key)
            cards.append(card.model_copy(update={"fields": tuple(k for k in card.fields if k in catalog)}))
        changes["card"] = tuple(cards)
    if config.widgets is not None:
        kept_widgets: list[TotalWidget | SeriesWidget] = []
        for widget in config.widgets:
            if (info := catalog.get(widget.field)) is None:
                missing("widgets", widget.field)
            elif isinstance(widget, TotalWidget) and widget.aggregate not in info.aggregate:
                forbidden("widgets", widget.field, widget.aggregate)
            elif isinstance(widget, SeriesWidget) and (not info.history or info.kind not in _NUMERIC):
                warnings.append(ViewWarning("widgets", "history_missing", widget.field))
            else:
                kept_widgets.append(widget)
        changes["widgets"] = tuple(kept_widgets)
    return config.model_copy(update=changes), warnings


def auto_view(service: Service[Any, Any]) -> ViewConfig:
    """Вид без настроек: колонки и блоки `account_view_options`, блок карточки на каждый источник,
    итог каждого поля с `sum`, новые аккаунты сверху."""
    options = view_options(service)
    sources: dict[str, list[str]] = {}
    titles: dict[str, str] = {}
    for field in service.fields.values():
        if field.source == "system" or field.kind in {"object", "binary"}:
            continue
        group = field.source if field.namespace is None else f"data.{field.namespace}"
        titles.setdefault(group, _SOURCE_TITLES.get(field.source, field.namespace or field.source))
        sources.setdefault(group, []).append(field.key)
    return ViewConfig(
        columns=tuple(ViewColumn(field=key) for key in options.default_columns),
        filters=(ViewFilterTab(blocks=options.default_blocks),),
        sort=ViewSort(field="created_at", desc=True),
        card=tuple(ViewCardBlock(title=titles[group], fields=tuple(keys)) for group, keys in sources.items()),
        widgets=tuple(
            TotalWidget(type="total", field=field.key, aggregate="sum")
            for field in service.fields.values()
            if "sum" in field.aggregate
        ),
    )


_SOURCE_TITLES = {"profile": "Профиль", "attributes": "Атрибуты"}


def resolve_view(
    service: Service[Any, Any],
    shared: SavedServiceView,
    personal: SavedServiceView | None,
    code: ViewConfig | None,
) -> ServiceView:
    """Собрать итоговый вид по частям: личный, общий, в коде, автоматический."""
    layers: list[tuple[ViewSource, ViewConfig]] = []
    if personal is not None:
        layers.append(("personal", personal.config))
    layers.append(("shared", shared.config))
    if code is not None:
        layers.append(("code", code))
    auto = auto_view(service)
    values: dict[str, Any] = {}
    sources: dict[ViewPart, ViewSource] = {}
    warnings: list[ViewWarning] = []
    for part in VIEW_PARTS:
        source, value = next(
            ((name, layer) for name, layer in layers if getattr(layer, part) is not None), ("auto", auto)
        )
        checked, found = _check(service, ViewConfig.model_validate({part: getattr(value, part)}))
        values[part] = getattr(checked, part)
        sources[part] = source
        warnings.extend(found)
    config = ViewConfig.model_validate(values)
    columns = column_catalog(service)
    if sources["columns"] != "auto":
        shown = {column.field for column in config.columns or ()}
        warnings.extend(
            ViewWarning("columns", "field_new", field.key)
            for field in columns
            if field.source != "system" and field.kind not in {"object", "list"} and field.key not in shown
        )
    used = _referenced(config) | {w.key for w in warnings if w.code == "field_new"}
    known = {field.key: field for field in columns} | dict(service.fields)
    return ServiceView(
        service.name,
        config,
        sources,
        tuple(warnings),
        tuple(info for key, info in known.items() if key in used),
        shared,
        personal,
    )


def _referenced(config: ViewConfig) -> set[str]:
    keys = {column.field for column in config.columns or ()}
    keys.update(key for card in config.card or () for key in card.fields)
    keys.update(widget.field for widget in config.widgets or ())
    if config.sort is not None:
        keys.add(config.sort.field)
    return keys


class ServiceViews:
    """Виды списка аккаунтов: `hub.views`.

    Вид хранится для сервиса во всех пространствах: общий (`owner=None`) и личный для каждого
    пользователя. Вид, заданный в коде, передаётся в `resolve` параметром `code`; HTTP API берёт
    его из `create_identity_api(views=...)`.
    """

    __slots__ = ("_hub",)

    def __init__(self, hub: IdentityHub) -> None:
        self._hub = hub

    async def get(self, service: str, *, owner: str | None = None) -> SavedServiceView:
        """Сохранённый вид как есть, без проверки по каталогу. Нет записи — пустой вид с ревизией 0."""
        resolved = await self._hub.resolve_service(service)
        _check_owner(owner)
        return SavedServiceView.from_row(
            resolved.name, owner, await self._hub._store.get_service_view(resolved.name, owner)
        )

    async def save(
        self,
        service: str,
        view: ViewConfig | Mapping[str, Any],
        *,
        revision: int,
        actor: str,
        owner: str | None = None,
    ) -> SavedServiceView:
        """Записать переданные части поверх сохранённых с проверкой ревизии.

        Неизвестное поле, блок фильтров или недоступный агрегат дают `ValidationFailed` с именем,
        устаревшая ревизия — `ConcurrentModification`.
        """
        resolved = await self._hub.resolve_service(service)
        _check_owner(owner)
        _check_actor(actor)
        if type(revision) is not int or revision < 0:
            raise ValidationFailed("revision должна быть целым числом от 0")
        patch = ViewConfig.parse(view)
        if not patch.to_json():
            raise ValidationFailed("нужно передать хотя бы одну часть вида")
        validate_view(resolved, patch)
        current = await self.get(resolved.name, owner=owner)
        if current.revision != revision:
            raise ConcurrentModification(
                "service_view", _view_key(resolved.name, owner), revision, current.revision
            )
        return await self._put(
            resolved.name, owner, current.config.to_json() | patch.to_json(), revision, actor
        )

    async def reset(
        self,
        service: str,
        part: ViewPart | None = None,
        *,
        actor: str,
        owner: str | None = None,
        revision: int | None = None,
    ) -> SavedServiceView:
        """Удалить сохранённую часть (`None` — все части): её снова даёт следующий источник.

        Без `revision` сброс повторяется при параллельной записи; с ней устаревшая ревизия даёт
        `ConcurrentModification`.
        """
        resolved = await self._hub.resolve_service(service)
        _check_owner(owner)
        _check_actor(actor)
        if part is not None and part not in VIEW_PARTS:
            raise ValidationFailed(f"неизвестная часть вида: {part}")
        if revision is not None and (type(revision) is not int or revision < 0):
            raise ValidationFailed("revision должна быть целым числом от 0")
        for _ in range(5):
            current = await self.get(resolved.name, owner=owner)
            expected = current.revision if revision is None else revision
            if current.revision != expected:
                raise ConcurrentModification(
                    "service_view", _view_key(resolved.name, owner), expected, current.revision
                )
            config = {} if part is None else {k: v for k, v in current.config.to_json().items() if k != part}
            if current.revision == 0 or config == current.config.to_json():
                return current
            try:
                return await self._put(resolved.name, owner, config, expected, actor)
            except ConcurrentModification:
                if revision is not None:
                    raise
        raise ConcurrentModification("service_view", _view_key(resolved.name, owner))

    async def resolve(
        self,
        service: str,
        *,
        owner: str | None = None,
        code: ViewConfig | Mapping[str, Any] | None = None,
    ) -> ServiceView:
        """Итоговый вид для пользователя `owner` (None — без личного вида) с источниками частей."""
        resolved = await self._hub.resolve_service(service)
        _check_owner(owner)
        declared = ViewConfig.parse(code) if code is not None else None
        shared = await self.get(resolved.name)
        personal = await self.get(resolved.name, owner=owner) if owner is not None else None
        return resolve_view(resolved, shared, personal, declared)

    async def _put(
        self, service: str, owner: str | None, config: dict[str, Any], revision: int, actor: str
    ) -> SavedServiceView:
        if len(json.dumps(config, ensure_ascii=False).encode()) > _MAX_CONFIG_BYTES:
            raise ValidationFailed("вид сервиса больше 64 КиБ")
        row = await self._hub._store.put_service_view(
            service, owner, config, expected_revision=revision, actor=actor
        )
        return SavedServiceView.from_row(service, owner, row)


def _view_key(service: str, owner: str | None) -> str:
    return service if owner is None else f"{service}:{owner}"


def _check_owner(owner: str | None) -> None:
    if owner is not None and (not isinstance(owner, str) or not 1 <= len(owner.strip()) <= _MAX_OWNER):
        raise ValidationFailed("owner: непустая строка до 256 символов или None")


def _check_actor(actor: str) -> None:
    if not isinstance(actor, str) or not actor.strip():
        raise ValidationFailed("для записи вида нужен actor")
