"""EnvSecretStore resolving prefixed environment variables inside Plane 1."""

from __future__ import annotations

import os
import re
from collections.abc import MutableMapping

from sourdough.foundation.contracts.secrets import MaskedSecret
from sourdough.foundation.errors import NotFoundError, ValidationFailedError

_VALID_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,128}$")


class EnvSecretStore:
    """Port 4 backend reading/writing secrets under a strict instance-scoped env prefix."""

    store_name = "env"

    def __init__(
        self,
        *,
        prefix: str = "SOURDOUGH_SECRET_",
        environ: MutableMapping[str, str] | None = None,
    ) -> None:
        if not prefix:
            raise ValidationFailedError("EnvSecretStore requires a non-empty env_prefix.")
        self._prefix = prefix
        self._env = os.environ if environ is None else environ

    def _env_var(self, secret_ref_or_key: str) -> str:
        raw = (
            secret_ref_or_key.removeprefix("envref:")
            if secret_ref_or_key.startswith("envref:")
            else secret_ref_or_key
        )
        normalized = raw.upper().replace("-", "_").replace(".", "_")
        if not _VALID_KEY_RE.fullmatch(normalized):
            raise ValidationFailedError(f"Invalid env secret key '{secret_ref_or_key}'.")
        return f"{self._prefix}{normalized}"

    def has_secret(self, secret_ref: str) -> bool:
        try:
            var = self._env_var(secret_ref)
        except ValidationFailedError:
            return False
        return bool(self._env.get(var, "").strip())

    def resolve_secret(self, secret_ref: str) -> MaskedSecret:
        var = self._env_var(secret_ref)
        value = self._env.get(var, "").strip()
        if not value:
            raise NotFoundError(
                f"Secret '{secret_ref}' is not set (expected env var '{var}').",
                hint=f"Export {var} in the Control Plane environment.",
            )
        return MaskedSecret(value)

    def put_secret(self, key: str, secret: str) -> str:
        if not secret.strip():
            raise ValidationFailedError("Secret value must not be empty or whitespace-only.")
        clean = key.removeprefix("envref:")
        var = self._env_var(clean)
        self._env[var] = secret
        return f"envref:{clean}"

    def delete_secret(self, key: str) -> bool:
        var = self._env_var(key)
        if var not in self._env:
            return False
        del self._env[var]
        return True
