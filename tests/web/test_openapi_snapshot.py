"""Совместимость HTTP API с контрактом прошлого выпуска."""

import warnings
from copy import deepcopy

import pytest
from scripts import openapi_snapshot as snapshot

QUERY = "/v1/spaces/{space}/accounts/query"
COMMAND = "/v1/spaces/{space}/accounts/{id}/commands"


def test_openapi_matches_release_contract():
    previous = snapshot.load_snapshot()
    current = snapshot.current_openapi()
    assert not (errors := snapshot.compatibility_errors(previous, current)), "\n".join(errors)
    if previous != current:
        warnings.warn(snapshot.UPDATE_MESSAGE, stacklevel=1)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("remove", "удалено"),
        ("type", "изменило тип"),
        ("optional", "стало необязательным"),
        ("nullable", "теперь допускает null"),
    ],
)
def test_check_rejects_incompatible_response_field(monkeypatch, capsys, mutation, message):
    previous = snapshot.load_snapshot()
    current = deepcopy(previous)
    response = current["components"]["schemas"]["MeResponse"]
    field = response["properties"]["name"]
    if mutation == "remove":
        del response["properties"]["name"]
        response["required"].remove("name")
    elif mutation == "type":
        field["type"] = "integer"
    elif mutation == "optional":
        response["required"].remove("name")
    else:
        field["type"] = ["string", "null"]

    monkeypatch.setattr(snapshot, "current_openapi", lambda: current)
    monkeypatch.setattr("sys.argv", ["openapi_snapshot.py", "--check"])
    assert snapshot.main() == 1
    assert f"GET /v1/me, ответ 200 (application/json).name {message}" in capsys.readouterr().err


def test_removed_path_and_method():
    previous = snapshot.load_snapshot()
    current = deepcopy(previous)
    del current["paths"]["/v1/me"]
    del current["paths"][QUERY]["post"]
    assert snapshot.compatibility_errors(previous, current) == [
        "Путь /v1/me удалён",
        f"POST {QUERY} удалён",
    ]


def test_incompatible_request_changes():
    previous = snapshot.load_snapshot()
    current = deepcopy(previous)
    current["paths"][QUERY]["post"]["parameters"].append(
        {"name": "mode", "in": "query", "required": True, "schema": {"type": "string"}}
    )
    schemas = current["components"]["schemas"]
    schemas["AccountQueryRequest"]["required"].append("sort")
    schemas["AccountCommandRequest"]["properties"]["action"]["enum"].remove("set_note")
    errors = snapshot.compatibility_errors(previous, current)
    assert len(errors) == 3
    assert (
        f"POST {COMMAND}, тело запроса (application/json).action "
        "больше не принимает прежние значения перечисления"
    ) in errors
    assert f"POST {QUERY}, параметр mode (query) стал обязательным" in errors
    assert f"POST {QUERY}, тело запроса (application/json).sort стало обязательным" in errors


def test_nested_response_field():
    previous = snapshot.load_snapshot()
    current = deepcopy(previous)
    del current["components"]["schemas"]["ServiceQuotaResponse"]["properties"]["limit"]
    assert (
        "GET /v1/spaces/{space}/services/{service}, ответ 200 (application/json)"
        ".operations[].quotas[].limit удалено"
    ) in snapshot.compatibility_errors(previous, current)


def test_check_reports_compatible_additions(monkeypatch, capsys):
    previous = snapshot.load_snapshot()
    current = deepcopy(previous)
    response = current["components"]["schemas"]["MeResponse"]
    response["properties"]["label"] = {"type": "string"}
    response["required"].append("label")
    current["paths"][QUERY]["post"]["parameters"].append(
        {"name": "mode", "in": "query", "required": False, "schema": {"type": "string"}}
    )
    current["components"]["schemas"]["AccountCommandRequest"]["properties"]["action"]["enum"].append(
        "new_action"
    )

    monkeypatch.setattr(snapshot, "current_openapi", lambda: current)
    monkeypatch.setattr("sys.argv", ["openapi_snapshot.py", "--check"])
    assert snapshot.main() == 0
    output = capsys.readouterr()
    assert "обновите снимок" in output.out
    assert not output.err
