"""FileSecretStore reading container secret mounts (/run/secrets/<name>, O_NOFOLLOW, 0o600)."""

from __future__ import annotations

import errno
import os
import pathlib
import re

from sourdough.foundation.contracts.secrets import MaskedSecret
from sourdough.foundation.errors import NotFoundError, ValidationFailedError

_VALID_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _parse_key(secret_ref_or_key: str) -> str:
    key = (
        secret_ref_or_key.removeprefix("file:")
        if secret_ref_or_key.startswith("file:")
        else secret_ref_or_key
    )
    if not _VALID_KEY_RE.fullmatch(key) or key in {".", ".."}:
        raise ValidationFailedError(
            f"Invalid file secret key '{secret_ref_or_key}'.",
            hint="Use strictly alphanumeric, '.', '_', or '-' characters (no path separators).",
        )
    return key


class FileSecretStore:
    """Port 4 default container backend backed by 0o600 files under a dedicated directory."""

    store_name = "file"

    def __init__(self, secrets_dir: pathlib.Path) -> None:
        self._dir = secrets_dir

    def _target(self, key: str) -> pathlib.Path:
        return self._dir / _parse_key(key)

    def has_secret(self, secret_ref: str) -> bool:
        try:
            path = self._target(secret_ref)
        except ValidationFailedError:
            return False
        return path.is_file() and not path.is_symlink()

    def resolve_secret(self, secret_ref: str) -> MaskedSecret:
        path = self._target(secret_ref)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.ELOOP}:
                raise NotFoundError(
                    f"Secret '{secret_ref}' is not available in FileSecretStore.",
                    hint="Mount the secret file (non-symlink, 0o600) under secrets_dir.",
                ) from None
            raise
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            value = handle.read().strip()
        if not value:
            raise NotFoundError(f"Secret '{secret_ref}' file is empty.")
        return MaskedSecret(value)

    def put_secret(self, key: str, secret: str) -> str:
        clean_key = _parse_key(key)
        if not secret:
            raise ValidationFailedError("Secret value must be non-empty.")
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = self._dir / clean_key
        tmp = self._dir / f".{clean_key}.tmp"
        fd = os.open(
            tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(secret)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
            os.chmod(target, 0o600)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return f"file:{clean_key}"

    def delete_secret(self, key: str) -> bool:
        path = self._target(key)
        if not path.exists() and not path.is_symlink():
            return False
        path.unlink()
        return True
