"""Снимок HTTP-контракта /v1 и проверка совместимости с прошлым выпуском."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from identity_hub import IdentityHub
from identity_hub.testing import MemoryStore
from identity_hub.web import create_identity_api

SNAPSHOT = Path(__file__).resolve().parents[1] / "tests" / "web" / "openapi-v1.json"
UPDATE_MESSAGE = (
    "OpenAPI изменился. Перед выпуском обновите снимок командой scripts/openapi_snapshot.py --write."
)
HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}

type Schema = dict[str, Any]


def _without_generated_examples(value: Any) -> Any:
    if isinstance(value, dict):
        # Litestar подставляет списки примеров для схем через генератор случайных данных.
        return {
            key: _without_generated_examples(item)
            for key, item in value.items()
            if not (key == "examples" and isinstance(item, list))
        }
    if isinstance(value, (list, tuple)):
        return [_without_generated_examples(item) for item in value]
    return value


def current_openapi() -> Schema:
    app = create_identity_api(hub=IdentityHub(store=MemoryStore()), auth=lambda request: None)
    return _without_generated_examples(app.openapi_schema.to_schema())


def load_snapshot() -> Schema:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def _resolve(document: Schema, schema: Schema) -> Schema:
    while "$ref" in schema:
        target = document
        for key in schema["$ref"].removeprefix("#/").split("/"):
            target = target[key.replace("~1", "/").replace("~0", "~")]
        schema = target
    return schema


def _variants(document: Schema, schema: Schema) -> list[tuple[str, Schema]]:
    schema = _resolve(document, schema)
    alternatives = schema.get("oneOf", schema.get("anyOf"))
    if alternatives is not None:
        return [variant for item in alternatives for variant in _variants(document, item)]
    kind = schema.get("type", "любое значение")
    kinds = kind if isinstance(kind, list) else [kind]
    if schema.get("nullable"):
        kinds = [*kinds, "null"]
    return [(kind, schema) for kind in kinds]


def _enum(schema: Schema) -> list[Any] | None:
    if "const" in schema:
        return [schema["const"]]
    return schema.get("enum")


class _Comparison:
    def __init__(self, previous: Schema, current: Schema) -> None:
        self.previous = previous
        self.current = current

    def schema(
        self,
        old: Schema,
        new: Schema,
        label: str,
        *,
        response: bool,
        ancestors: frozenset[tuple[int, int]] = frozenset(),
    ) -> list[str]:
        old_variants = _variants(self.previous, old)
        new_variants = _variants(self.current, new)
        old_types = {kind for kind, _ in old_variants}
        new_types = {kind for kind, _ in new_variants}
        if response:
            if new_types - old_types == {"null"} and old_types <= new_types:
                return [f"{label} теперь допускает null"]
            if old_types - {"null"} != new_types - {"null"}:
                return [
                    f"{label} изменило тип ({', '.join(sorted(old_types))} → {', '.join(sorted(new_types))})"
                ]

        errors = []
        for kind, old_variant in old_variants:
            candidates = [
                self.fields(old_variant, new_variant, label, response=response, ancestors=ancestors)
                for new_kind, new_variant in new_variants
                if kind == new_kind
            ]
            if candidates:
                errors.extend(min(candidates, key=len))
            elif not response and _enum(old_variant) is not None and "любое значение" not in new_types:
                errors.append(f"{label} больше не принимает прежние значения перечисления")
        return errors

    def fields(
        self,
        old: Schema,
        new: Schema,
        label: str,
        *,
        response: bool,
        ancestors: frozenset[tuple[int, int]],
    ) -> list[str]:
        pair = (id(old), id(new))
        if pair in ancestors:
            return []
        ancestors = ancestors | {pair}
        errors = []
        old_fields, new_fields = old.get("properties", {}), new.get("properties", {})
        old_required, new_required = set(old.get("required", ())), set(new.get("required", ()))
        if response:
            for name in sorted(old_fields.keys() - new_fields.keys()):
                errors.append(f"{label}.{name} удалено")
            for name in sorted((old_required - new_required) & new_fields.keys()):
                errors.append(f"{label}.{name} стало необязательным")
        else:
            for name in sorted(new_required - old_required):
                errors.append(f"{label}.{name} стало обязательным")
            old_enum, new_enum = _enum(old), _enum(new)
            if new_enum is not None and (
                old_enum is None or any(value not in new_enum for value in old_enum)
            ):
                errors.append(f"{label} больше не принимает прежние значения перечисления")

        for name in sorted(old_fields.keys() & new_fields.keys()):
            errors.extend(
                self.schema(
                    old_fields[name],
                    new_fields[name],
                    f"{label}.{name}",
                    response=response,
                    ancestors=ancestors,
                )
            )
        for key, suffix in (("items", "[]"), ("additionalProperties", ".*")):
            old_child, new_child = old.get(key, {}), new.get(key, {})
            if isinstance(old_child, dict) and isinstance(new_child, dict) and (old_child or new_child):
                errors.extend(
                    self.schema(old_child, new_child, label + suffix, response=response, ancestors=ancestors)
                )
        return errors

    def operation(self, old_path: Schema, new_path: Schema, method: str, label: str) -> list[str]:
        old, new = old_path[method], new_path[method]
        old_params = _parameters(self.previous, old_path, old)
        new_params = _parameters(self.current, new_path, new)
        errors = []
        for (location, name), parameter in sorted(new_params.items()):
            field = f"{label}, параметр {name} ({location})"
            previous = old_params.get((location, name), {})
            if parameter.get("required") and not previous.get("required"):
                errors.append(f"{field} стал обязательным")
            if previous:
                errors.extend(
                    self.schema(
                        previous.get("schema", {}), parameter.get("schema", {}), field, response=False
                    )
                )

        old_body = _resolve(self.previous, old.get("requestBody", {}))
        new_body = _resolve(self.current, new.get("requestBody", {}))
        if new_body.get("required") and not old_body.get("required"):
            errors.append(f"{label}, тело запроса стало обязательным")
        for media, content in sorted(new_body.get("content", {}).items()):
            previous = old_body.get("content", {}).get(media)
            if previous is not None:
                errors.extend(
                    self.schema(
                        previous.get("schema", {}),
                        content.get("schema", {}),
                        f"{label}, тело запроса ({media})",
                        response=False,
                    )
                )

        for status, old_response in sorted(old["responses"].items()):
            field = f"{label}, ответ {status}"
            new_response = new.get("responses", {}).get(status)
            if new_response is None:
                errors.append(f"{field} удалён")
                continue
            old_content = _resolve(self.previous, old_response).get("content", {})
            new_content = _resolve(self.current, new_response).get("content", {})
            for media, content in sorted(old_content.items()):
                if media not in new_content:
                    errors.append(f"{field} больше не содержит {media}")
                    continue
                errors.extend(
                    self.schema(
                        content.get("schema", {}),
                        new_content[media].get("schema", {}),
                        f"{field} ({media})",
                        response=True,
                    )
                )
        return errors


def _parameters(document: Schema, path: Schema, operation: Schema) -> dict[tuple[str, str], Schema]:
    parameters = [
        _resolve(document, item) for item in path.get("parameters", []) + operation.get("parameters", [])
    ]
    return {(item["in"], item["name"]): item for item in parameters}


def compatibility_errors(previous: Schema, current: Schema) -> list[str]:
    comparison = _Comparison(previous, current)
    errors = []
    for path, old_path in sorted(previous["paths"].items()):
        if path != "/v1" and not path.startswith("/v1/"):
            continue
        new_path = current["paths"].get(path)
        if new_path is None:
            errors.append(f"Путь {path} удалён")
            continue
        for method in sorted(old_path.keys() & HTTP_METHODS):
            label = f"{method.upper()} {path}"
            if method not in new_path:
                errors.append(f"{label} удалён")
            else:
                errors.extend(comparison.operation(old_path, new_path, method, label))
    return list(dict.fromkeys(errors))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="Перезаписать снимок OpenAPI")
    mode.add_argument("--check", action="store_true", help="Проверить совместимость со снимком")
    args = parser.parse_args()
    current = current_openapi()
    if args.write:
        with SNAPSHOT.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(current, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        print(f"Снимок OpenAPI записан в {SNAPSHOT.relative_to(SNAPSHOT.parents[2])}")
        return 0

    previous = load_snapshot()
    if errors := compatibility_errors(previous, current):
        print("\n".join(errors), file=sys.stderr)
        return 1
    if previous != current:
        print(UPDATE_MESSAGE)
    else:
        print("OpenAPI совпадает со снимком.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
