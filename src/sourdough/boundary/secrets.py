"""AES-256-GCM server-side SecretStore and linear-time fail-closed SecretScrubber."""

from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import json
import os
import re
import secrets
import stat
import threading
import urllib.parse
from typing import TYPE_CHECKING, Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from sourdough.kernel.errors import InvariantError, NotFoundError, ValidationError

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterable, Iterator

REDACTED_TOKEN: Final[str] = "[REDACTED:secret]"
_REDACTED_BYTES: Final[bytes] = REDACTED_TOKEN.encode("ascii")
_MIN_SECRET_LEN: Final[int] = 6
_PCT_HEX_RE: Final[re.Pattern[str]] = re.compile(r"%[0-9A-F]{2}")
_PEM_BEGIN_RE: Final[re.Pattern[str]] = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,32}PRIVATE KEY(?: BLOCK)?-----"
)
_PEM_END_RE: Final[re.Pattern[str]] = re.compile(
    r"-----END [A-Z0-9 ]{0,32}PRIVATE KEY(?: BLOCK)?-----"
)

_STATIC_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    # Single linear O(n) pattern for complete or truncated PEM private key blocks.
    re.compile(
        r"-----BEGIN [A-Z0-9 ]{0,32}PRIVATE KEY(?: BLOCK)?-----"
        r"(?:[\s\S]*?-----END [A-Z0-9 ]{0,32}PRIVATE KEY(?: BLOCK)?-----|[\s\S]*)"
    ),
    re.compile(
        r"(?i)\b(authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)"
        r"(?!\[REDACTED:secret\](?:[\s\"',;}{]|$))[^\s\"',;}{]+"
    ),
    re.compile(
        r"(?i)\b(bearer\s+)(?=[A-Za-z0-9\-._~+/=]{12,})"
        r"(?=[A-Za-z0-9\-._~+/]*(?:[0-9+/=]|(?-i:[a-z][A-Z])|\.[A-Za-z0-9\-_~+/]))"
        r"[A-Za-z0-9\-._~+/]{11,}[A-Za-z0-9\-_~+/=]=*"
    ),
    re.compile(
        r"(?i)\b(basic\s+)(?=[A-Za-z0-9+/=]{12,})"
        r"(?=[A-Za-z0-9+/]*(?:[0-9+=]|(?-i:[a-z][A-Z])))"
        r"[A-Za-z0-9+/]{12,}={0,2}(?![A-Za-z0-9+/=])"
    ),
    re.compile(r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{28,}\b"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{16,}\b"),
    re.compile(
        r"(?i)((?:[?&]|&amp;)(?:api_key|apikey|token|access_token|secret|signature|sig|"
        r"x-amz-signature|x-amz-security-token|x-amz-credential)=)"
        r"(?!\[REDACTED:secret\](?:[&\s\"'<]|$))[^&\s\"'<]+"
    ),
)


def _fsync_dir(directory: pathlib.Path) -> None:
    fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


def _write_temp_0600(directory: pathlib.Path, prefix: str, data: bytes) -> pathlib.Path:
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / f".{prefix}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    owned_fd: int | None = fd
    try:
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "wb")
        owned_fd = None
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        if owned_fd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_fd)
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _atomic_write_0600(path: pathlib.Path, data: bytes) -> None:
    tmp = _write_temp_0600(path.parent, path.name, data)
    try:
        tmp.replace(path)
        _fsync_dir(path.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _validate_vault_stat(st: os.stat_result, name: str, *, require_0600: bool) -> None:
    if not stat.S_ISREG(st.st_mode):
        raise InvariantError("corrupt_vault_file", f"Vault file is not regular: {name}")
    if require_0600 and (st.st_mode & 0o077) != 0:
        raise InvariantError("insecure_vault_key", f"Vault file permissions too open: {name}")


def _read_regular_nofollow(path: pathlib.Path, *, require_0600: bool) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InvariantError(
            "corrupt_vault_file", f"Unsafe or unreadable vault file: {path.name}"
        ) from exc
    owned_fd: int | None = fd
    try:
        _validate_vault_stat(os.fstat(fd), path.name, require_0600=require_0600)
        handle = os.fdopen(fd, "rb")
        owned_fd = None
        with handle:
            raw: bytes = handle.read()
            return raw
    except BaseException:
        if owned_fd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_fd)
        raise


def _expand_secret_variants(secret: str) -> tuple[str, ...]:
    if len(secret) < _MIN_SECRET_LEN:
        return ()
    variants: set[str] = {secret}
    for encoded in (
        urllib.parse.quote(secret, safe=""),
        urllib.parse.quote(secret, safe="/"),
        urllib.parse.quote_plus(secret),
    ):
        if encoded != secret:
            variants.add(encoded)
            variants.add(_PCT_HEX_RE.sub(lambda m: m.group(0).lower(), encoded))
    for ensure_ascii in (True, False):
        escaped = json.dumps(secret, ensure_ascii=ensure_ascii)[1:-1]
        if escaped != secret:
            variants.add(escaped)
        if "/" in escaped:
            variants.add(escaped.replace("/", r"\/"))
    raw_bytes = secret.encode("utf-8")
    for encoder in (base64.b64encode, base64.urlsafe_b64encode):
        b64 = encoder(raw_bytes).decode("ascii")
        if len(b64) >= 8:
            variants.add(b64)
            unpadded = b64.rstrip("=")
            if len(unpadded) >= 8:
                variants.add(unpadded)
    return tuple(sorted(variants, key=len, reverse=True))


type _VaultSig = tuple[int, int, int, int, int, int, int, int, int, int]


class LocalAesGcmSecretStore:
    """Server-only per-company AES-256-GCM vault (`<company_dir>/vault.enc` + `vault.key`)."""

    def __init__(self, company_dir: pathlib.Path) -> None:
        """Initialize encrypted secret store bound to `<company_dir>`."""
        self._company_dir = company_dir.resolve()
        self._key_path = self._company_dir / "vault.key"
        self._enc_path = self._company_dir / "vault.enc"
        self._lock_path = self._company_dir / "vault.lock"
        self._lock = threading.RLock()
        self._cache_sig: _VaultSig | None = None
        self._plaintext_cache: dict[str, str] = {}

    def _current_vault_sig(self) -> _VaultSig | None:
        try:
            es, ks = os.lstat(self._enc_path), os.lstat(self._key_path)
        except OSError:
            return None
        if not (
            stat.S_ISREG(es.st_mode) and stat.S_ISREG(ks.st_mode) and (ks.st_mode & 0o077) == 0
        ):
            return None
        return (
            es.st_dev,
            es.st_ino,
            es.st_mtime_ns,
            es.st_ctime_ns,
            es.st_size,
            ks.st_dev,
            ks.st_ino,
            ks.st_mtime_ns,
            ks.st_ctime_ns,
            ks.st_size,
        )

    def _invalidate_cache(self) -> None:
        self._cache_sig = None
        self._plaintext_cache.clear()

    @contextlib.contextmanager
    def _vault_lock(self) -> Iterator[None]:
        """Serialize vault operations across threads, instances, and processes via `vault.lock`."""
        with self._lock:
            self._company_dir.mkdir(parents=True, exist_ok=True)
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(self._lock_path), flags, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    with contextlib.suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_existing_key(self) -> bytes | None:
        raw = _read_regular_nofollow(self._key_path, require_0600=True)
        if raw is None:
            return None
        if len(raw) != 32:
            raise InvariantError("corrupt_vault_key", "Vault key must be exactly 32 bytes.")
        return raw

    def _load_or_create_key(self, *, existing_vault: dict[str, dict[str, str]]) -> bytes:
        existing = self._read_existing_key()
        if existing is not None:
            return existing
        if existing_vault:
            raise InvariantError("missing_vault_key", "vault.enc exists without vault.key.")
        key = os.urandom(32)
        tmp = _write_temp_0600(self._company_dir, "vault.key", key)
        try:
            try:
                os.link(str(tmp), str(self._key_path))
                _fsync_dir(self._company_dir)
            except FileExistsError:
                winner = self._read_existing_key()
                if winner is None:
                    raise InvariantError(
                        "missing_vault_key", "Concurrent vault.key vanished."
                    ) from None
                return winner
            else:
                return key
        finally:
            tmp.unlink(missing_ok=True)

    def _load_map(self) -> dict[str, dict[str, str]]:
        raw_bytes = _read_regular_nofollow(self._enc_path, require_0600=False)
        if raw_bytes is None:
            return {}
        try:
            loaded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvariantError("corrupt_vault_file", "Vault ciphertext file is invalid.") from exc
        if not isinstance(loaded, dict):
            raise InvariantError("corrupt_vault_file", "Vault ciphertext root must be a map.")
        out: dict[str, dict[str, str]] = {}
        for ref, entry in loaded.items():
            if (
                not isinstance(ref, str)
                or not ref
                or not isinstance(entry, dict)
                or not isinstance(entry.get("n"), str)
                or not isinstance(entry.get("c"), str)
            ):
                raise InvariantError("corrupt_vault_record", f"Malformed vault record {ref!r}.")
            out[ref] = {"n": entry["n"], "c": entry["c"]}
        return out

    def _cache_store_if_stable(
        self, pre_sig: _VaultSig | None, store_ref: str, plaintext: str
    ) -> None:
        post_sig = self._current_vault_sig()
        if pre_sig is not None and post_sig == pre_sig:
            if self._cache_sig != pre_sig:
                self._plaintext_cache.clear()
                self._cache_sig = pre_sig
            self._plaintext_cache[store_ref] = plaintext
        else:
            self._invalidate_cache()

    def put(self, store_ref: str, plaintext: str) -> None:
        """Encrypt `plaintext` with AAD bound to `store_ref` and persist atomically."""
        if not store_ref or "\x00" in store_ref:
            raise ValidationError("invalid_store_ref", "Secret store_ref must be non-empty.")
        with self._vault_lock():
            vault = self._load_map()
            key = self._load_or_create_key(existing_vault=vault)
            nonce = os.urandom(12)
            ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), store_ref.encode("utf-8"))
            vault[store_ref] = {
                "n": base64.b64encode(nonce).decode("ascii"),
                "c": base64.b64encode(ct).decode("ascii"),
            }
            self._invalidate_cache()
            _atomic_write_0600(self._enc_path, json.dumps(vault, sort_keys=True).encode("utf-8"))

    def get(self, store_ref: str) -> str:
        """Decrypt and return `plaintext` in server memory strictly for outbound injection."""
        with self._lock:
            sig = self._current_vault_sig()
            if sig is not None and sig == self._cache_sig:
                if store_ref in self._plaintext_cache:
                    return self._plaintext_cache[store_ref]
            else:
                self._invalidate_cache()
        with self._vault_lock():
            pre_sig = self._current_vault_sig()
            if pre_sig is None or pre_sig != self._cache_sig:
                self._invalidate_cache()
            vault = self._load_map()
            key = self._read_existing_key()
            if key is None:
                if vault:
                    raise InvariantError("missing_vault_key", "vault.enc exists without vault.key.")
                raise NotFoundError("secret_not_found", f"Secret not found: {store_ref}")
            entry = vault.get(store_ref)
            if entry is None:
                raise NotFoundError("secret_not_found", f"Secret not found: {store_ref}")
            try:
                nonce = base64.b64decode(entry["n"], validate=True)
                ct = base64.b64decode(entry["c"], validate=True)
            except (binascii.Error, ValueError) as exc:
                raise InvariantError(
                    "corrupt_vault_record", f"Invalid base64 for {store_ref}."
                ) from exc
            if len(nonce) != 12 or len(ct) < 16:
                raise InvariantError(
                    "corrupt_vault_record", f"Invalid AES-GCM lengths for {store_ref}."
                )
            try:
                plaintext = (
                    AESGCM(key).decrypt(nonce, ct, store_ref.encode("utf-8")).decode("utf-8")
                )
            except (InvalidTag, ValueError, UnicodeDecodeError) as exc:
                raise InvariantError(
                    "secret_decrypt_failed", f"Decrypt failed for {store_ref}."
                ) from exc
            self._cache_store_if_stable(pre_sig, store_ref, plaintext)
            return plaintext

    def delete(self, store_ref: str) -> bool:
        """Idempotently delete encrypted payload for `store_ref`."""
        with self._vault_lock():
            vault = self._load_map()
            self._invalidate_cache()
            if store_ref not in vault:
                return False
            del vault[store_ref]
            _atomic_write_0600(self._enc_path, json.dumps(vault, sort_keys=True).encode("utf-8"))
            return True

    def list_refs(self) -> tuple[str, ...]:
        """Return sorted encrypted secret references currently stored on disk."""
        with self._vault_lock():
            return tuple(sorted(self._load_map()))


class SecretScrubber:
    """Thread-safe scrubber and detector for registered dynamic and static secrets."""

    def __init__(self, initial_secrets: Iterable[str] = ()) -> None:
        """Initialize scrubber with optional initial active secret values."""
        self._lock = threading.RLock()
        self._raw_secrets: set[str] = set()
        self._variants: tuple[str, ...] = ()
        self._variant_bytes: tuple[bytes, ...] = ()
        for value in initial_secrets:
            self.register(value)

    def register(self, secret: str) -> None:
        """Register an active or draining secret value and all encoded variants."""
        with self._lock:
            if len(secret) < _MIN_SECRET_LEN or secret in self._raw_secrets:
                return
            self._raw_secrets.add(secret)
            merged = set(self._variants)
            merged.update(_expand_secret_variants(secret))
            self._variants = tuple(sorted(merged, key=len, reverse=True))
            self._variant_bytes = tuple(
                sorted((v.encode("utf-8") for v in self._variants), key=len, reverse=True)
            )

    def max_variant_bytes(self) -> int:
        """Return byte length of the longest registered secret variant, or 0 if none."""
        with self._lock:
            return len(self._variant_bytes[0]) if self._variant_bytes else 0

    def contains_secret(self, text: str) -> bool:
        """Return True when `text` contains any registered secret or static credential pattern."""
        if not text:
            return False
        with self._lock:
            variants = self._variants
        if any(variant in text for variant in variants):
            return True
        return any(pattern.search(text) is not None for pattern in _STATIC_PATTERNS)

    def contains_secret_bytes(self, data: bytes) -> bool:
        """Fail-closed secret detector over arbitrary UTF-8 or binary byte payloads."""
        if not data:
            return False
        with self._lock:
            v_bytes = self._variant_bytes
        if any(vb in data for vb in v_bytes):
            return True
        latin = data.decode("latin-1")
        return any(pattern.search(latin) is not None for pattern in _STATIC_PATTERNS)

    def _scrub_static(self, text: str) -> str:
        out = text
        for pattern in _STATIC_PATTERNS:
            if pattern.groups:
                out = pattern.sub(rf"\g<1>{REDACTED_TOKEN}", out)
            else:
                out = pattern.sub(REDACTED_TOKEN, out)
        return out

    def scrub_text(self, text: str) -> str:
        """Replace all registered secrets and static credential patterns with `REDACTED_TOKEN`."""
        if not text:
            return text
        with self._lock:
            variants = self._variants
        out = text
        for variant in variants:
            if variant in out:
                out = out.replace(variant, REDACTED_TOKEN)
        return self._scrub_static(out)

    def scrub_bytes(self, data: bytes) -> bytes:
        """Scrub registered secrets and static patterns from UTF-8 or binary byte payloads."""
        if not data:
            return data
        try:
            decoded = data.decode("utf-8")
        except UnicodeDecodeError:
            with self._lock:
                v_bytes = self._variant_bytes
            out = data
            for vb in v_bytes:
                if vb in out:
                    out = out.replace(vb, _REDACTED_BYTES)
            scrubbed_latin = self._scrub_static(out.decode("latin-1"))
            return scrubbed_latin.encode("latin-1")
        scrubbed = self.scrub_text(decoded)
        return data if scrubbed == decoded else scrubbed.encode("utf-8")


class PemStreamScrubber:
    """Stateful cross-line / cross-frame PEM private-key scrubber for streaming outputs."""

    def __init__(self, *scrubbers: SecretScrubber) -> None:
        """Initialize with one or more `SecretScrubber` instances applied in order."""
        self._scrubbers = scrubbers
        self._in_pem = False

    def _scrub_pem_body(self, body: str, *, full_redaction: str) -> tuple[str, bool]:
        if self._in_pem:
            end_m = _PEM_END_RE.search(body)
            if end_m is None:
                return full_redaction, True
            body = REDACTED_TOKEN + body[end_m.end() :]
            self._in_pem = False
        pos = 0
        while (begin_m := _PEM_BEGIN_RE.search(body, pos)) is not None:
            end_m = _PEM_END_RE.search(body, begin_m.end())
            if end_m is None:
                self._in_pem = True
                break
            pos = end_m.end()
        return body, False

    def scrub_line(self, line: str) -> str:
        """Scrub one streamed text line while redacting multi-line PEM private-key bodies."""
        body, fully_redacted = self._scrub_pem_body(line, full_redaction=REDACTED_TOKEN)
        if fully_redacted:
            return body
        out = body
        for scrubber in self._scrubbers:
            out = scrubber.scrub_text(out)
        return out

    def scrub_sse_frame(self, frame_bytes: bytes) -> bytes:
        """Scrub one raw SSE frame preserving delimiters while redacting split PEM blocks."""
        text = frame_bytes.decode("latin-1")
        sep = "\r\n\r\n" if text.endswith("\r\n\r\n") else "\n\n" if text.endswith("\n\n") else ""
        body = text[: len(text) - len(sep)]
        redacted_body, fully_redacted = self._scrub_pem_body(
            body, full_redaction=f": {REDACTED_TOKEN}{sep or '\n\n'}"
        )
        if fully_redacted:
            return redacted_body.encode("ascii")
        out = redacted_body.encode("latin-1")
        for scrubber in self._scrubbers:
            out = scrubber.scrub_bytes(out)
        return out + sep.encode("latin-1")
