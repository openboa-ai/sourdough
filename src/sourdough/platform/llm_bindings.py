"""L1 host-level explicit LLM transport bindings (`<data_dir>/llm.json`, mode `0600`).

Stores strictly non-secret provider transport bindings configured explicitly by the host
operator (`sourdough llm bind <provider> --method cli|api`). Never scrapes or stores
provider OAuth tokens or API keys, and never enables local CLI inference implicitly.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import stat
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from sourdough.foundation.errors import ValidationError
from sourdough.platform.sovereignty import _atomic_write_text_0600

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterator

    from sourdough.foundation.types import LlmBindingMethod, LlmProviderName

DEFAULT_CLI_BINARIES: Final[dict[LlmProviderName, str]] = {
    "openai": "codex",
    "anthropic": "claude",
    "google": "gemini",
}
_VALID_PROVIDERS: Final[frozenset[str]] = frozenset({"openai", "anthropic", "google"})
_VALID_METHODS: Final[frozenset[str]] = frozenset({"api", "cli"})
_TOP_LEVEL_KEYS: Final[frozenset[str]] = frozenset({"schema_version", "providers"})
_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._@:+-]{1,128}$")
_O_NOFOLLOW: Final[int] = getattr(os, "O_NOFOLLOW", 0)


def _err(code: str, msg: str) -> ValidationError:
    return ValidationError(code, msg)


_PROVIDER_MAP: Final[dict[str, LlmProviderName]] = {
    "openai": "openai",
    "anthropic": "anthropic",
    "google": "google",
}
_METHOD_MAP: Final[dict[str, LlmBindingMethod]] = {"api": "api", "cli": "cli"}


def validate_provider_name(raw: str) -> LlmProviderName:
    """Validate canonical LLM provider family name."""
    if (p := _PROVIDER_MAP.get(raw.strip().lower())) is not None:
        return p
    raise _err("invalid_llm_provider", f"Unsupported LLM provider {raw!r}.")


def validate_binding_method(raw: str) -> LlmBindingMethod:
    """Validate explicit host LLM transport method (`api` or `cli`)."""
    if (m := _METHOD_MAP.get(raw.strip().lower())) is not None:
        return m
    raise _err("invalid_llm_method", f"Unsupported LLM binding method {raw!r}.")


def _validate_binary(provider: LlmProviderName, raw: str | None) -> str:
    candidate = DEFAULT_CLI_BINARIES[provider] if raw is None else raw.strip()
    if not candidate or len(candidate) > 256 or candidate.startswith("-"):
        raise _err("invalid_cli_binary", f"Invalid CLI binary reference {candidate!r}.")
    if "/" in candidate and (not candidate.startswith("/") or candidate.endswith("/")):
        raise _err("invalid_cli_binary", f"CLI binary must be absolute or bare: {candidate!r}.")
    segments = candidate[1:].split("/") if candidate.startswith("/") else [candidate]
    if not segments or any(
        not s or s in {".", ".."} or not _SEGMENT_RE.fullmatch(s) for s in segments
    ):
        raise _err("invalid_cli_binary", f"Invalid CLI binary path {candidate!r}.")
    return candidate


@contextlib.contextmanager
def _lock_file_nofollow(lock_path: pathlib.Path) -> Iterator[None]:
    """Acquire an exclusive flock without following symlinks on the lock file."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise _err("invalid_llm_bindings_file", f"Refusing symlinked lock file: {lock_path}")
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_APPEND | os.O_WRONLY | _O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise _err("invalid_llm_bindings_file", f"Cannot open lock {lock_path}: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _err("invalid_llm_bindings_file", f"Lock path must be regular: {lock_path}")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _read_regular_file_nofollow(path: pathlib.Path) -> str | None:
    """Read UTF-8 text via `O_NOFOLLOW` + `fstat(S_ISREG)`; return `None` strictly on ENOENT."""
    try:
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        msg = f"Refusing symlinked bindings file: {path}" if exc.errno == errno.ELOOP else f"{exc}"
        raise _err("invalid_llm_bindings_file", msg) from exc
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise _err("invalid_llm_bindings_file", f"Bindings path must be regular: {path}")
        return fh.read()


@dataclass(frozen=True, slots=True)
class HostLlmBinding:
    """One explicit host-level transport binding for a provider family."""

    provider: LlmProviderName
    method: LlmBindingMethod
    binary: str | None = None

    def to_dict(self) -> dict[str, str]:
        """Serialize binding entry for `<data_dir>/llm.json`."""
        out: dict[str, str] = {"method": self.method}
        if self.method == "cli":
            out["binary"] = self.binary or DEFAULT_CLI_BINARIES[self.provider]
        return out


def _parse_provider_entry(
    path: pathlib.Path, raw_key: object, raw_val: object
) -> tuple[LlmProviderName, HostLlmBinding]:
    if (
        not isinstance(raw_key, str)
        or raw_key not in _VALID_PROVIDERS
        or not isinstance(raw_val, dict)
    ):
        raise _err("invalid_llm_bindings_file", f"Invalid entry {raw_key!r} in {path}.")
    provider = validate_provider_name(raw_key)
    raw_method = raw_val.get("method")
    if not isinstance(raw_method, str) or raw_method not in _VALID_METHODS:
        raise _err("invalid_llm_bindings_file", f"Invalid method {raw_method!r} in {path}.")
    method = validate_binding_method(raw_method)
    allowed = {"method", "binary"} if method == "cli" else {"method"}
    if set(raw_val.keys()) - allowed:
        raise _err("invalid_llm_bindings_file", f"Unexpected keys for '{provider}' in {path}.")
    binary: str | None = None
    if method == "cli":
        raw_bin = raw_val.get("binary")
        if raw_bin is not None and not isinstance(raw_bin, str):
            raise _err("invalid_llm_bindings_file", f"Invalid binary for '{provider}' in {path}.")
        binary = _validate_binary(provider, raw_bin)
    return provider, HostLlmBinding(provider=provider, method=method, binary=binary)


def _parse_bindings_payload(
    path: pathlib.Path, raw_text: str
) -> dict[LlmProviderName, HostLlmBinding]:
    try:
        loaded = json.loads(raw_text)
    except ValueError as exc:
        raise _err("invalid_llm_bindings_file", f"Failed to parse {path}: {exc}") from exc
    if not isinstance(loaded, dict) or (set(loaded.keys()) - _TOP_LEVEL_KEYS):
        raise _err("invalid_llm_bindings_file", f"{path} must be a valid schema v1 JSON object.")
    ver = loaded.get("schema_version")
    if isinstance(ver, bool) or ver != 1 or not isinstance(loaded.get("providers"), dict):
        raise _err("invalid_llm_bindings_file", f"{path} requires schema_version=1 and providers.")
    return dict(_parse_provider_entry(path, k, v) for k, v in loaded["providers"].items())


class HostLlmBindingStore:
    """Atomic, flock-guarded `<data_dir>/llm.json` explicit provider-binding registry."""

    def __init__(self, data_dir: pathlib.Path) -> None:
        """Bind store to `<data_dir>/llm.json` (created strictly on explicit `bind()`)."""
        self._data_dir = data_dir
        self._path = data_dir / "llm.json"
        self._lock_path = data_dir / ".llm.json.lock"

    @property
    def path(self) -> pathlib.Path:
        """Return canonical path to `<data_dir>/llm.json`."""
        return self._path

    def _assert_not_symlink(self) -> None:
        for p in (self._path, self._lock_path):
            if p.is_symlink():
                raise _err("invalid_llm_bindings_file", f"Refusing symlinked bindings path: {p}")

    def _read_locked(self) -> dict[LlmProviderName, HostLlmBinding]:
        self._assert_not_symlink()
        raw_text = _read_regular_file_nofollow(self._path)
        return {} if raw_text is None else _parse_bindings_payload(self._path, raw_text)

    def _write_locked(self, bindings: dict[LlmProviderName, HostLlmBinding]) -> None:
        self._assert_not_symlink()
        self._data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "providers": {p: bindings[p].to_dict() for p in sorted(bindings)},
        }
        _atomic_write_text_0600(self._path, json.dumps(payload, indent=2, sort_keys=True) + "\n")

    def list_bindings(self) -> dict[LlmProviderName, HostLlmBinding]:
        """Return all explicitly configured host provider bindings."""
        self._assert_not_symlink()
        if not self._path.exists():
            return {}
        with _lock_file_nofollow(self._lock_path):
            return self._read_locked()

    def get(self, provider: LlmProviderName) -> HostLlmBinding | None:
        """Return explicit host binding for `provider`, or `None` if unbound."""
        return self.list_bindings().get(provider)

    def has_cli_bindings(self) -> bool:
        """Return True strictly when at least one provider is explicitly bound to `cli`."""
        return any(b.method == "cli" for b in self.list_bindings().values())

    def bind(
        self,
        provider: LlmProviderName,
        *,
        method: LlmBindingMethod,
        binary: str | None = None,
    ) -> HostLlmBinding:
        """Persist an explicit host provider binding (`api` or `cli`) atomically at mode `0600`."""
        self._assert_not_symlink()
        resolved_bin = _validate_binary(provider, binary) if method == "cli" else None
        binding = HostLlmBinding(provider=provider, method=method, binary=resolved_bin)
        with _lock_file_nofollow(self._lock_path):
            bindings = self._read_locked()
            bindings[provider] = binding
            self._write_locked(bindings)
        return binding

    def unbind(self, provider: LlmProviderName) -> bool:
        """Remove an explicit host binding for `provider`; return True if one existed."""
        self._assert_not_symlink()
        if not self._path.exists():
            return False
        with _lock_file_nofollow(self._lock_path):
            bindings = self._read_locked()
            removed = bindings.pop(provider, None) is not None
            if removed:
                self._write_locked(bindings)
            return removed
