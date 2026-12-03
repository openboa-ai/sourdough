"""Port 4 SecretStore adapters (file, env, scoped macOS keychain, fail-closed registry)."""

from sourdough.runtime.secrets.env import EnvSecretStore
from sourdough.runtime.secrets.file import FileSecretStore
from sourdough.runtime.secrets.keychain import KeychainSecretStore
from sourdough.runtime.secrets.registry import create_secret_store

__all__ = [
    "EnvSecretStore",
    "FileSecretStore",
    "KeychainSecretStore",
    "create_secret_store",
]
