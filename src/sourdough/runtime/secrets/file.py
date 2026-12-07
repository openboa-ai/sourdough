"""FileSecretStore reading container secret mounts (/run/secrets/<name>, O_NOFOLLOW, 0o600)."""

from __future__ import annotations

import errno
import os
import pathlib
import re
import tempfile

from sourdough.foundation.contracts.secrets import MaskedSecret
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)

_VALID_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_READONLY_ERRNOS = frozenset({errno.EROFS, errno.EACCES, errno.EPERM})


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


def _write_secret_file(directory: pathlib.Path, clean_key: str, secret: str) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / clean_key
    fd, tmp_name = tempfile.mkstemp(prefix=f".{clean_key}.", suffix=".tmp", dir=directory)
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(secret)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        os.chmod(target, 0o600)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _read_nonblank_secret(path: pathlib.Path) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ELOOP, errno.ENOTDIR}:
            return None
        raise
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        value = handle.read().strip()
    return value or None


class FileSecretStore:
    """Port 4 default container backend backed by 0o600 files under a dedicated directory.

    When primary ``secrets_dir`` is mounted read-only (e.g. ``/run/secrets:ro`` in hardened
    containers), writes fall back transparently to Plane 1 ``write_dir`` (``/data/secrets``)
    and reads resolve ``write_dir`` before ``secrets_dir`` so Board rotations and OAuth 2.1
    refreshes persist without mutating read-only operator mounts. Writing to ``secrets_dir``
    clears any shadowed copy in ``write_dir`` so reads always observe the latest value.
    """

    store_name = "file"

    def __init__(self, secrets_dir: pathlib.Path, *, write_dir: pathlib.Path | None = None) -> None:
        self._dir = secrets_dir
        self._write_dir = write_dir if write_dir != secrets_dir else None

    def _read_candidates(self, key: str) -> list[pathlib.Path]:
        clean = _parse_key(key)
        paths: list[pathlib.Path] = []
        if self._write_dir is not None:
            paths.append(self._write_dir / clean)
        paths.append(self._dir / clean)
        return paths

    def has_secret(self, secret_ref: str) -> bool:
        try:
            candidates = self._read_candidates(secret_ref)
        except ValidationFailedError:
            return False
        for path in candidates:
            if not path.is_file() or path.is_symlink():
                continue
            try:
                if _read_nonblank_secret(path) is not None:
                    return True
            except OSError:
                continue
        return False

    def resolve_secret(self, secret_ref: str) -> MaskedSecret:
        for path in self._read_candidates(secret_ref):
            value = _read_nonblank_secret(path)
            if value is not None:
                return MaskedSecret(value)
        raise NotFoundError(
            f"Secret '{secret_ref}' is not available in FileSecretStore.",
            hint="Store via PUT /v1/admin/secrets/<key> or mount a 0o600 file under secrets_dir.",
        )

    def put_secret(self, key: str, secret: str) -> str:
        clean_key = _parse_key(key)
        if not secret.strip():
            raise ValidationFailedError("Secret value must not be empty or whitespace-only.")
        try:
            _write_secret_file(self._dir, clean_key, secret)
        except OSError as exc:
            if exc.errno not in _READONLY_ERRNOS or self._write_dir is None:
                raise PreconditionFailedError(
                    f"Secrets directory '{self._dir}' is not writable ({exc.strerror or exc}).",
                    hint="Mount secrets_dir writable or configure a writable secret backend.",
                ) from None
        else:
            if self._write_dir is not None:
                (self._write_dir / clean_key).unlink(missing_ok=True)
            return f"file:{clean_key}"
        try:
            _write_secret_file(self._write_dir, clean_key, secret)
        except OSError as exc:
            raise PreconditionFailedError(
                f"Fallback secrets directory '{self._write_dir}' is not writable: {exc}.",
                hint="Verify Plane 1 data_dir permissions before storing secrets.",
            ) from None
        return f"file:{clean_key}"

    def delete_secret(self, key: str) -> bool:
        clean_key = _parse_key(key)
        deleted = False
        for directory in [d for d in (self._write_dir, self._dir) if d is not None]:
            path = directory / clean_key
            if not path.exists() and not path.is_symlink():
                continue
            try:
                path.unlink()
                deleted = True
            except OSError as exc:
                if exc.errno in _READONLY_ERRNOS:
                    raise PreconditionFailedError(
                        f"Secret '{clean_key}' lives on read-only mount '{directory}'.",
                        hint="Remove the secret file from the operator mount outside Plane 1.",
                    ) from None
                raise
        return deleted
