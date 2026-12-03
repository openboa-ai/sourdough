"""Backend-agnostic Port 4 SecretStore Contract Test Suite."""

from __future__ import annotations

import pathlib
import stat

import pytest

from sourdough.foundation.config import SecretsConfig
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.errors import DomainRefused, NotFoundError, ValidationFailedError
from sourdough.runtime.secrets import (
    EnvSecretStore,
    FileSecretStore,
    KeychainSecretStore,
    create_secret_store,
)


@pytest.fixture(params=["file", "env"])
def secret_store(request: pytest.FixtureRequest, tmp_path: pathlib.Path) -> SecretStore:
    if request.param == "file":
        return FileSecretStore(tmp_path / "secrets")
    return EnvSecretStore(prefix="SD_TEST_SECRET_", environ={})


def test_secret_store_crud_and_single_consumption_contract(secret_store: SecretStore) -> None:
    assert secret_store.has_secret("llm_key") is False
    with pytest.raises(NotFoundError):
        secret_store.resolve_secret("llm_key")

    ref = secret_store.put_secret("llm_key", "super-secret-value")
    assert secret_store.has_secret(ref) is True

    masked = secret_store.resolve_secret(ref)
    assert "super-secret-value" not in repr(masked)
    assert masked.reveal() == "super-secret-value"
    with pytest.raises(RuntimeError):
        masked.reveal()

    assert secret_store.delete_secret(ref) is True
    assert secret_store.has_secret(ref) is False
    assert secret_store.delete_secret(ref) is False


def test_file_secret_store_rejects_traversal_symlinks_and_enforces_0600(
    tmp_path: pathlib.Path,
) -> None:
    secrets_dir = tmp_path / "secrets"
    store = FileSecretStore(secrets_dir)
    ref = store.put_secret("api_key", "secret-123")
    assert ref == "file:api_key"
    assert stat.S_IMODE((secrets_dir / "api_key").stat().st_mode) == 0o600

    with pytest.raises(ValidationFailedError):
        store.resolve_secret("file:../etc/passwd")

    outside = tmp_path / "outside.txt"
    outside.write_text("do-not-read", encoding="utf-8")
    link = secrets_dir / "linked"
    link.symlink_to(outside)
    assert store.has_secret("file:linked") is False
    with pytest.raises(NotFoundError):
        store.resolve_secret("file:linked")


def test_keychain_secret_store_requires_explicit_scoped_service_name() -> None:
    with pytest.raises(DomainRefused):
        KeychainSecretStore(service_name="")
    with pytest.raises(DomainRefused):
        create_secret_store(SecretsConfig(backend="keychain", keychain_service=None))
