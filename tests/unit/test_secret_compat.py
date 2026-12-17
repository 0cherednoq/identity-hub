"""Переходные вызовы 2.0."""

from pathlib import Path

import pytest

from identity_hub import (
    EnvSecretsProvider,
    FileSecretsProvider,
    IdentityHub,
    SecretValue,
    Service,
    StaticSecretsProvider,
    ValidationFailed,
)
from identity_hub.testing import MemoryStore
from tests.fixtures.services import FAKE_TG

pytestmark = pytest.mark.unit


def test_provider_stubs_accept_legacy_arguments_without_loading_keys(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OLD_KEYS", "некорректный формат")
    with pytest.warns(DeprecationWarning, match="EnvSecretsProvider"):
        EnvSecretsProvider("OLD_KEYS", "OLD_FINGERPRINTS")
    with pytest.warns(DeprecationWarning, match="FileSecretsProvider"):
        FileSecretsProvider(tmp_path / "missing", fingerprint_path=tmp_path / "also-missing")
    with pytest.warns(DeprecationWarning, match="StaticSecretsProvider"):
        StaticSecretsProvider({}, "old", fingerprint_keys={}, fingerprint_active="old")


async def test_hub_accepts_legacy_options() -> None:
    with pytest.warns(DeprecationWarning, match="secrets"):
        hub = IdentityHub(None, object(), [FAKE_TG], store=MemoryStore())
    await hub.start()
    assert hub.service(FAKE_TG.name) is FAKE_TG
    await hub.aclose()
    with pytest.warns(DeprecationWarning, match="secret_storage"):
        hub = IdentityHub(store=MemoryStore(), secret_storage="plaintext")
    await hub.aclose()
    with pytest.warns(DeprecationWarning, match="strict_events"):
        hub = IdentityHub(store=MemoryStore(), strict_events=False)
    await hub.aclose()
    with pytest.raises(ValidationFailed, match="secret_storage"):
        IdentityHub(store=MemoryStore(), secret_storage="encrypted")


def test_secret_value_is_a_string() -> None:
    value = SecretValue("строка")
    assert isinstance(value, str) and value == value.reveal() == "строка"


def test_service_accepts_legacy_plaintext_option() -> None:
    with pytest.warns(DeprecationWarning, match="profile_encrypted"):
        assert Service("legacy", "Legacy", profile_encrypted=False).name == "legacy"
    with pytest.raises(
        ValidationFailed, match=r"profile_encrypted удалён; уберите параметр и переведите базу на версии 1\.x"
    ):
        Service("legacy", "Legacy", profile_encrypted=True)
