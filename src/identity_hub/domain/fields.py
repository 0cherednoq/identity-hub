"""Каталог полей сервиса, построенный из схем Pydantic."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping, Set
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from types import MappingProxyType, UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, SecretBytes, SecretStr
from pydantic_core import to_jsonable_python

from identity_hub.enums import AuthState, Availability, Lifecycle, Standing
from identity_hub.errors import ValidationFailed

__all__ = ["DataField", "DataNamespace", "FieldCatalog", "FieldInfo"]

type FieldSource = Literal["system", "profile", "attributes", "data"]
type FieldKind = Literal[
    "integer", "number", "decimal", "text", "enum", "bool", "date", "datetime", "list", "object", "binary"
]

_NAMESPACE = re.compile(r"[a-z][a-z0-9_]*(\.[a-z0-9_]+)*")
_NUMERIC_AGGREGATES = frozenset({"count", "sum", "avg", "min", "max"})


@dataclass(frozen=True, slots=True)
class DataField:
    """Подпись и возможности поля в метаданных Annotated."""

    title: str
    unit: str | None = None
    description: str | None = None
    aggregate: Set[str] = frozenset()
    history: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "aggregate", frozenset(self.aggregate))


@dataclass(frozen=True, slots=True)
class DataNamespace:
    """Схема документа и её версия."""

    model: type[BaseModel]
    version: int = 1


@dataclass(frozen=True, slots=True)
class FieldInfo:
    """Описание поля с отдельным путём внутри документа."""

    key: str
    source: FieldSource
    namespace: str | None
    path: tuple[str, ...]
    kind: FieldKind
    title: str
    unit: str | None = None
    description: str | None = None
    choices: tuple[Any, ...] = ()
    filterable: bool = True
    sortable: bool = True
    aggregate: frozenset[str] = frozenset()
    history: bool = False

    def to_json(self) -> dict[str, Any]:
        """Вернуть запись каталога в виде JSON-совместимого словаря."""
        return dict(to_jsonable_python({**asdict(self), "aggregate": sorted(self.aggregate)}))


class FieldCatalog(Mapping[str, FieldInfo]):
    """Каталог с поиском по полному ключу."""

    def __init__(self, fields: Iterable[FieldInfo]) -> None:
        entries: dict[str, FieldInfo] = {}
        for item in fields:
            if item.key in entries:
                raise ValidationFailed(f"{item.key}: ключ поля повторяется")
            entries[item.key] = item
        self._entries = MappingProxyType(entries)

    def __getitem__(self, key: str) -> FieldInfo:
        return self._entries[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def to_json(self) -> list[dict[str, Any]]:
        """Вернуть записи каталога в порядке объявления."""
        return [item.to_json() for item in self.values()]


def check_namespace(namespace: str) -> None:
    if len(namespace) > 128 or not _NAMESPACE.fullmatch(namespace):
        raise ValidationFailed(f"неймспейс {namespace!r}: формат `farm.notcoin`, до 128 символов")


def build_catalog(
    profile: type[BaseModel],
    attributes: type[BaseModel],
    data: Mapping[str, DataNamespace | type[BaseModel]],
) -> FieldCatalog:
    entries = list(_system_fields())
    entries.extend(_model_fields(profile, "profile"))
    entries.extend(_model_fields(attributes, "attributes"))
    for name, declaration in data.items():
        check_namespace(name)
        namespace = declaration if isinstance(declaration, DataNamespace) else DataNamespace(declaration)
        if type(namespace.version) is not int or namespace.version < 1:
            raise ValidationFailed(f"data.{name}: версия схемы должна быть целым числом от 1")
        entries.extend(_model_fields(namespace.model, "data", name))
    return FieldCatalog(entries)


def _system_fields() -> Iterator[FieldInfo]:
    for name, title, annotation in (
        ("external_ref", "Внешний идентификатор", str),
        ("lifecycle", "Жизненный цикл", Lifecycle),
        ("standing", "Состояние аккаунта", Standing),
        ("auth", "Авторизация", AuthState),
        ("availability", "Доступность", Availability),
        ("tags", "Теги", list),
        ("note", "Заметка", str),
        ("created_at", "Создан", datetime),
        ("updated_at", "Обновлён", datetime),
        ("last_leased_at", "Последняя аренда", datetime),
        ("error_score", "Оценка ошибок", float),
    ):
        kind, choices = _kind(annotation)
        yield FieldInfo(
            name,
            "system",
            None,
            (name,),
            kind,
            title,
            choices=choices,
            filterable=kind != "list",
            sortable=kind != "list",
        )


def _model_fields(
    model: type[BaseModel],
    source: FieldSource,
    namespace: str | None = None,
    path: tuple[str, ...] = (),
    ancestors: tuple[type[BaseModel], ...] = (),
) -> Iterator[FieldInfo]:
    if model in ancestors:
        return
    for name, field in model.model_fields.items():
        annotation, annotation_metadata = field_annotation(field.annotation)
        if _is_secret(annotation):
            continue
        item_path = (*path, name)
        prefix = (source,) if namespace is None else (source, namespace)
        key = ".".join((*prefix, *item_path))
        kind, choices = _kind(annotation)
        all_metadata = (*field.metadata, *annotation_metadata)
        metadata = next((item for item in all_metadata if isinstance(item, DataField)), None)
        if metadata is not None:
            _validate_metadata(key, kind, all_metadata, metadata)
        scalar = kind not in ("list", "object", "binary")
        yield FieldInfo(
            key,
            source,
            namespace,
            item_path,
            kind,
            metadata.title if metadata else (field.title or name),
            unit=metadata.unit if metadata else None,
            description=(
                metadata.description if metadata and metadata.description is not None else field.description
            ),
            choices=choices,
            filterable=scalar,
            sortable=scalar,
            aggregate=frozenset(metadata.aggregate) if metadata else frozenset(),
            history=metadata.history if metadata else False,
        )
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            yield from _model_fields(annotation, source, namespace, item_path, (*ancestors, model))


def field_annotation(annotation: Any) -> tuple[Any, tuple[Any, ...]]:
    """Раскрыть Optional и извлечь вложенные метаданные Annotated."""
    origin = get_origin(annotation)
    if origin is Annotated:
        inner, *metadata = get_args(annotation)
        unwrapped, nested = field_annotation(inner)
        return unwrapped, (*nested, *metadata)
    if origin in (Union, UnionType):
        members = tuple(member for member in get_args(annotation) if member is not type(None))
        if len(members) == 1:
            return field_annotation(members[0])
    return annotation, ()


def _is_secret(annotation: Any) -> bool:
    origin = get_origin(annotation)
    if origin in (Union, UnionType, Annotated):
        return any(_is_secret(arg) for arg in get_args(annotation))
    return isinstance(annotation, type) and issubclass(annotation, (SecretStr, SecretBytes))


def _kind(annotation: Any) -> tuple[FieldKind, tuple[Any, ...]]:
    origin = get_origin(annotation)
    if origin is Literal:
        return "enum", tuple(to_jsonable_python(value) for value in get_args(annotation))
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return "enum", tuple(to_jsonable_python(member.value) for member in annotation)
    if origin in (list, tuple, set, frozenset) or annotation in (list, tuple, set, frozenset):
        return "list", ()
    if isinstance(annotation, type):
        for base, kind in _SCALAR_KINDS:
            if issubclass(annotation, base):
                return kind, ()
    return "object", ()


_SCALAR_KINDS: tuple[tuple[type, FieldKind], ...] = (
    (bool, "bool"),
    (int, "integer"),
    (float, "number"),
    (Decimal, "decimal"),
    (str, "text"),
    (bytes, "binary"),
    (datetime, "datetime"),
    (date, "date"),
)


def _validate_metadata(
    key: str, kind: FieldKind, field_metadata: tuple[Any, ...], metadata: DataField
) -> None:
    if kind in ("integer", "number", "decimal"):
        allowed = _NUMERIC_AGGREGATES
    elif kind in ("date", "datetime"):
        allowed = frozenset({"min", "max"})
    elif kind in ("text", "enum", "bool"):
        allowed = frozenset({"count"})
    else:
        allowed = frozenset()
    if invalid := metadata.aggregate - allowed:
        raise ValidationFailed(f"{key}: недопустимые агрегаты {sorted(invalid)}")
    if metadata.history and kind in ("list", "object", "binary"):
        raise ValidationFailed(f"{key}: история доступна только для скалярных полей")
    if metadata.history and kind == "text":
        limits = [
            limit for item in field_metadata if (limit := getattr(item, "max_length", None)) is not None
        ]
        if not limits or min(limits) > 256:
            raise ValidationFailed(f"{key}: для истории текста нужен max_length до 256")
