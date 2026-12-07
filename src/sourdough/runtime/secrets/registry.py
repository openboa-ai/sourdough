"""Fail-closed factory selecting the configured Port 4 SecretStore backend."""

from __future__ import annotations

import pathlib
from typing import assert_never

from sourdough.foundation.config import SecretsConfig
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.errors import DomainRefused
from sourdough.runtime.secrets.env import EnvSecretStore
from sourdough.runtime.secrets.file import FileSecretStore
from sourdough.runtime.secrets.keychain import KeychainSecretStore


def create_secret_store(
    config: SecretsConfig, *, data_dir: pathlib.Path | None = None
) -> SecretStore:
    """Instantiate the configured SecretStore backend fail-closed."""
    match config.backend:
        case "file":
            write_dir = (data_dir / "secrets") if data_dir is not None else None
            return FileSecretStore(pathlib.Path(config.secrets_dir), write_dir=write_dir)
        case "env":
            return EnvSecretStore(prefix=config.env_prefix)
        case "keychain":
            if not config.keychain_service:
                raise DomainRefused(
                    "secrets.keychain_service must be set when secrets.backend == 'keychain'."
                )
            return KeychainSecretStore(service_name=config.keychain_service)
        case other:
            assert_never(other)
