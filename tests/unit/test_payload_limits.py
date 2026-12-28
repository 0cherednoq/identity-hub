"""IMP-16 (I0.3): лимиты полезной нагрузки, версия AAD, SecretValue."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pydantic_core
import pytest

from identity_hub import IdentityCreate, IdentityHub, SpaceHandle, ValidationFailed
from identity_hub.domain.data import MAX_JSON_BYTES, MAX_JSON_DEPTH, json_depth, validate_json_payload
from identity_hub.domain.payloads import MAX_SECRET_BYTES, payload_dict


def _nested(depth: int) -> Any:
    value: Any = "leaf"
    for _ in range(depth):
        value = {"x": value}
    return value


# ------------------------------------------------------------------ JSON


def test_json_depth_limit() -> None:
    assert json_depth(_nested(MAX_JSON_DEPTH)) == MAX_JSON_DEPTH
    validate_json_payload(_nested(MAX_JSON_DEPTH), "profile")
    with pytest.raises(ValidationFailed, match="вложенность 17"):
        validate_json_payload(_nested(MAX_JSON_DEPTH + 1), "profile")
    assert json_depth([[], {}]) == 2 and json_depth("s") == 0


def test_json_size_boundary() -> None:
    overhead = len(pydantic_core.to_json({"k": ""}))
    exact = {"k": "a" * (MAX_JSON_BYTES - overhead)}
    assert len(pydantic_core.to_json(exact)) == MAX_JSON_BYTES
    validate_json_payload(exact, "attributes")
    with pytest.raises(ValidationFailed, match="64 KiB") as exc:
        validate_json_payload({"k": "a" * (MAX_JSON_BYTES - overhead + 1)}, "attributes")
    assert "aaaa" not in str(exc.value)  # в сообщении только размер, не содержимое


# ------------------------------------------------------------------ envelope


def test_secret_size_boundary() -> None:
    overhead = len(b'{"v":""}')
    value = "x" * (MAX_SECRET_BYTES - overhead)
    assert payload_dict({"v": value}) == {"v": value}
    with pytest.raises(ValidationFailed, match="512 KiB"):
        payload_dict({"v": value + "x"})


# ------------------------------------------------------------------ SecretValue


# ------------------------------------------------------------------ отказ до транзакции


class _NoTransaction(AssertionError):
    pass


@pytest.fixture
def space_without_tx(identity_hub: IdentityHub, monkeypatch: pytest.MonkeyPatch) -> SpaceHandle:
    space = identity_hub.space("limits", create=True)

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise _NoTransaction("транзакция не должна открываться для слишком большого ввода")

    monkeypatch.setattr(identity_hub._store, "transaction", forbidden)
    return space


@pytest.mark.parametrize(
    "spec",
    [
        {"attributes": {"deep": _nested(MAX_JSON_DEPTH + 1)}},
        {"labels": {f"k{n}": "v" * 256 for n in range(300)}},
    ],
    ids=["deep-attributes", "huge-labels"],
)
async def test_oversized_create_rejected_before_transaction(
    space_without_tx: SpaceHandle, identity_hub_service: Any, spec: dict[str, Any]
) -> None:
    with pytest.raises(ValidationFailed):
        await space_without_tx.identities.create(
            IdentityCreate(service=identity_hub_service, external_ref="+1", **spec), actor="test"
        )


async def test_oversized_update_rejected_before_transaction(space_without_tx: SpaceHandle) -> None:
    with pytest.raises(ValidationFailed):
        await space_without_tx.identities.update(
            uuid4(), labels={f"k{n}": "v" * 256 for n in range(300)}, actor="test"
        )
