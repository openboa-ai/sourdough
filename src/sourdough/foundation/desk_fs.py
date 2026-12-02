"""Pure-stdlib isolated Desk filesystem primitives, path validation, quotas, and Tier 0 helpers.

Shared by Zone 1 (Agent) and Zone 2 (Company) with zero zone or SQLite dependencies.
All Desk file operations enforce:
- 0o700 directories, 0o600 regular files
- O_NOFOLLOW + os.lstat/os.fstat symlink & hardlink (st_nlink > 1) rejection
- Canonical containment strictly inside desk_root
- Per-desk_root threading.RLock serialization for CAS and atomic .tmp.<pid>.<tid> swaps
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import stat
import threading
import weakref
from collections.abc import Callable, Mapping
from hashlib import sha256
from pathlib import Path
from time import time_ns
from typing import Any, Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from ..errors import AuthorizationRefused, ConflictRefused, DomainRefused
from . import fs_guard, git_helper, patterns, scrubbing

_O_NOFOLLOW = fs_guard.O_NOFOLLOW

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
SAFE_NAME_RE = patterns.SAFE_NAME_RE
DAILY_LOG_RE = re.compile(r"\d{4}-\d{2}-\d{2}\.md", re.ASCII)

MEMORY_MD_MAX_LINES = 200
MEMORY_MD_MAX_BYTES = 24_576
MEMORY_FILE_MAX_BYTES = 65_536
MEMORY_MAX_FILES = 256
MEMORY_TOTAL_MAX_BYTES = 4_194_304
EPISODE_MAX_FILES = 400
EPISODE_TOTAL_MAX_BYTES = 4_194_304
HARNESS_LOG_MAX_FILE_BYTES = 1_048_576
HARNESS_LOG_MAX_RUN_FILES = 32
HARNESS_LOG_MAX_RUN_BYTES = 2_097_152
HARNESS_LOG_MAX_DESK_FILES = 256
HARNESS_LOG_MAX_DESK_BYTES = 8_388_608
QUARANTINE_MAX_FILE_BYTES = 262_144
QUARANTINE_MAX_DESK_FILES = 32
QUARANTINE_MAX_DESK_BYTES = 1_048_576
SESSION_RECORD_MAX_BYTES = 262_144
SESSION_FILE_MAX_BYTES = 2_097_152
SESSION_TOTAL_ACTIVE_MAX_BYTES = 8_388_608
SESSION_TOTAL_ARCHIVE_MAX_BYTES = 8_388_608
READ_MAX_LINES = 500
READ_MAX_CHARS = 4_096
SEARCH_MAX_LIMIT = 50
_MAX_NON_MEMORY_READ_BYTES = 4_194_304

MEMORY_MD_CAP_ERROR = (
    "MEMORY.md exceeds 200 lines / 24576 bytes; move detailed notes to "
    "memory/topics/<slug>.md or memory/tasks/<slug>.md and keep MEMORY.md as a concise index."
)
MEMORY_MD_TRUNCATION_MARKER = "\n[MEMORY.md TRUNCATED AT 200L/24KiB CAP; USE desk.search OR desk.write TO REBALANCE]\n"
DAILY_LOG_CAP_MARKER = (
    "<!-- [DAILY_LOG_CAP_REACHED: 65536 bytes; further shift entries omitted] -->\n"
)
MEMORY_SUMMARY_NOTICE = (
    "Operational memory stays isolated inside the employee Desk; "
    "only published Artifacts and Messages are shared."
)

_DESK_LOCKS_GUARD = threading.Lock()
_DESK_LOCKS: weakref.WeakValueDictionary[str, _CrossProcessDeskLock] = (
    weakref.WeakValueDictionary()
)
_LIVE_RESTRICTED_SHIFTS_LOCK = threading.Lock()
_LIVE_RESTRICTED_SHIFTS: set[tuple[str, str]] = set()


class _CrossProcessDeskLock:
    """Reentrant thread + canonical cross-process OS flock anchored at <desk_root>/.harness/.desk.lock."""

    def __init__(self, resolved_root: Path) -> None:
        self._root = resolved_root
        self._rlock = threading.RLock()
        self._depth = 0
        self._fd: int | None = None

    def acquire(self) -> bool:
        self._rlock.acquire()
        if self._depth == 0:
            try:
                if (
                    fcntl is not None
                    and self._root.exists()
                    and not self._root.is_symlink()
                    and self._root.is_dir()
                ):
                    harness_dir = self._root / ".harness"
                    if harness_dir.is_symlink():
                        raise DomainRefused(
                            f"Symlinked .harness directory rejected under Desk: {self._root}"
                        )
                    ensure_private_dir(harness_dir, root_boundary=self._root)
                    lock_path = harness_dir / ".desk.lock"
                    if lock_path.is_symlink():
                        raise DomainRefused(
                            f"Symlinked Desk lock file rejected: {lock_path}"
                        )
                    flags = os.O_RDWR | os.O_CREAT | _O_NOFOLLOW
                    fd = os.open(lock_path, flags, 0o600)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX)
                    except BaseException:
                        os.close(fd)
                        raise
                    self._fd = fd
            except BaseException:
                self._rlock.release()
                raise
        self._depth += 1
        return True

    def release(self) -> None:
        if self._depth <= 0:
            self._rlock.release()
            return
        self._depth -= 1
        fd_to_close: int | None = None
        if self._depth == 0 and self._fd is not None:
            fd_to_close = self._fd
            self._fd = None
        try:
            if fd_to_close is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(fd_to_close, fcntl.LOCK_UN)
                finally:
                    os.close(fd_to_close)
        finally:
            self._rlock.release()

    def __enter__(self) -> _CrossProcessDeskLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


_MEMORY_SUBDIR_KINDS: Mapping[str, str] = {
    "topics": "topic",
    "tasks": "task",
    "procedures": "procedure",
}

strip_invisible_control_chars = scrubbing.strip_invisible_control_chars
scrub_secret_patterns_with_count = scrubbing.scrub_secret_patterns_with_count
validate_safe_name = patterns.validate_safe_name
derive_thread_key = patterns.derive_thread_key
pattern_subsumes = patterns.pattern_subsumes
ensure_private_dir = fs_guard.ensure_private_dir
resolve_contained_path = fs_guard.resolve_contained_path
resolve_desk_root = fs_guard.resolve_desk_root
_normalize_relpath_parts = fs_guard.normalize_relpath_parts
_read_regular_bytes_nolock = fs_guard.read_regular_bytes_nolock


def desk_lock(desk_root: Path) -> _CrossProcessDeskLock:
    """Return the reentrant thread + cross-process lock for a resolved desk_root."""
    resolved = desk_root.resolve()
    key = str(resolved)
    with _DESK_LOCKS_GUARD:
        lock = _DESK_LOCKS.get(key)
        if lock is None:
            lock = _CrossProcessDeskLock(resolved)
            _DESK_LOCKS[key] = lock
        return lock


def validate_slug(slug: str, label: str = "slug") -> str:
    """Validate a portable slug against SLUG_RE (lowercase ASCII letters, digits, hyphens)."""
    if (
        not isinstance(slug, str)
        or "\n" in slug
        or "\r" in slug
        or "\x00" in slug
        or SLUG_RE.fullmatch(slug) is None
    ):
        raise DomainRefused(f"Invalid {label}: {slug!r}")
    return slug


def validate_daily_log_filename(filename: str) -> str:
    """Validate a YYYY-MM-DD.md daily episodic log filename including calendar date validity."""
    if (
        not isinstance(filename, str)
        or "\n" in filename
        or "\r" in filename
        or "\x00" in filename
        or DAILY_LOG_RE.fullmatch(filename) is None
    ):
        raise DomainRefused(f"Invalid daily log filename: {filename!r}")
    date_part = filename[:-3]
    try:
        datetime.date.fromisoformat(date_part)
    except ValueError as exc:
        raise DomainRefused(
            f"Invalid calendar date in daily log: {filename!r}"
        ) from exc
    return filename


def validate_memory_relpath(
    relpath: str,
    *,
    mode: Literal["read", "write", "delete", "index"] = "read",
) -> tuple[str, str]:
    """Validate a Desk-relative path for the given access mode and return (normalized_path, kind)."""
    norm, parts = _normalize_relpath_parts(relpath)

    is_protected_ro = (
        norm == "AGENTS.md" or parts[0] == "skills" or parts[0] == ".harness"
    )

    if mode == "write":
        if is_protected_ro:
            raise AuthorizationRefused(
                f"Direct write to read-only or harness-internal path is denied: {norm}"
            )
        if norm == "MEMORY.md":
            return norm, "index"
        if parts[0] == "memory":
            if len(parts) == 2:
                validate_daily_log_filename(parts[1])
                return norm, "episode"
            if len(parts) == 3 and parts[1] in _MEMORY_SUBDIR_KINDS:
                if not parts[2].endswith(".md"):
                    raise DomainRefused(f"Memory file must end with .md: {norm}")
                validate_slug(parts[2][:-3], "memory_slug")
                return norm, _MEMORY_SUBDIR_KINDS[parts[1]]
        raise DomainRefused(f"Unsupported memory write path: {norm}")

    if mode == "delete":
        if is_protected_ro or norm == "MEMORY.md":
            raise AuthorizationRefused(
                f"Deleting protected Desk path is denied: {norm}"
            )
        if parts[0] == "memory":
            if len(parts) == 2 and DAILY_LOG_RE.fullmatch(parts[1]) is not None:
                raise AuthorizationRefused(
                    f"Deleting append-only daily episodic log is denied: {norm}"
                )
            if len(parts) == 3 and parts[1] in _MEMORY_SUBDIR_KINDS:
                if not parts[2].endswith(".md"):
                    raise DomainRefused(f"Memory file must end with .md: {norm}")
                validate_slug(parts[2][:-3], "memory_slug")
                return norm, _MEMORY_SUBDIR_KINDS[parts[1]]
        raise DomainRefused(f"Unsupported memory delete path: {norm}")

    if mode == "index":
        if norm == "MEMORY.md":
            return norm, "index"
        if parts[0] == "memory":
            if len(parts) == 2:
                validate_daily_log_filename(parts[1])
                return norm, "episode"
            if len(parts) == 3 and parts[1] in _MEMORY_SUBDIR_KINDS:
                if not parts[2].endswith(".md"):
                    raise DomainRefused(f"Memory file must end with .md: {norm}")
                validate_slug(parts[2][:-3], "memory_slug")
                return norm, _MEMORY_SUBDIR_KINDS[parts[1]]
        raise DomainRefused(f"Path is outside indexable operational memory: {norm}")

    # mode == "read"
    if norm == "MEMORY.md":
        return norm, "index"
    if norm == "AGENTS.md":
        return norm, "agents"
    if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
        validate_slug(parts[1], "skill_slug")
        return norm, "skill"
    if parts[0] == "memory":
        if len(parts) == 2:
            validate_daily_log_filename(parts[1])
            return norm, "episode"
        if len(parts) == 3 and parts[1] in _MEMORY_SUBDIR_KINDS:
            if not parts[2].endswith(".md"):
                raise DomainRefused(f"Memory file must end with .md: {norm}")
            validate_slug(parts[2][:-3], "memory_slug")
            return norm, _MEMORY_SUBDIR_KINDS[parts[1]]
    if (
        len(parts) == 4
        and parts[0] == ".harness"
        and parts[1] == "logs"
        and parts[3].endswith(".txt")
    ):
        validate_safe_name(parts[2], "run_id")
        validate_safe_name(parts[3][:-4], "call_id")
        return norm, "log"
    raise DomainRefused(f"Path is not readable via desk.read: {norm}")


def count_lines(text: str) -> int:
    """Return canonical line count matching Python splitlines()."""
    return len(text.splitlines())


def _atomic_write_bytes_nolock(
    path: Path, data: bytes, *, desk_root: Path | None = None
) -> None:
    fs_guard.atomic_write_bytes_nolock(path, data, root_boundary=desk_root)


def write_text_atomic(desk_root: Path, path: Path, text: str) -> str:
    """Write a projected or internal Desk text file atomically (0o600, O_NOFOLLOW) and return sha256."""
    encoded = text.encode("utf-8")
    with desk_lock(desk_root):
        _atomic_write_bytes_nolock(path, encoded, desk_root=desk_root)
    return sha256(encoded).hexdigest()


def read_text_strict(
    desk_root: Path,
    path: Path,
    *,
    label: str | None = None,
    max_bytes: int = _MAX_NON_MEMORY_READ_BYTES,
) -> str:
    """Read a regular non-symlink, non-hardlinked Desk file as UTF-8 under the Desk lock."""
    with desk_lock(desk_root):
        raw, _st = _read_regular_bytes_nolock(
            path,
            label=label or path.name,
            max_bytes=max_bytes,
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DomainRefused(
            f"Desk file is not valid UTF-8: {label or path.name}"
        ) from exc


def file_sha256(desk_root: Path, relpath: str) -> str:
    """Return the hex SHA-256 of a readable Desk file under the Desk lock."""
    norm, _kind = validate_memory_relpath(relpath, mode="read")
    with desk_lock(desk_root):
        target = resolve_contained_path(desk_root, norm)
        raw, _st = _read_regular_bytes_nolock(
            target, label=norm, max_bytes=_MAX_NON_MEMORY_READ_BYTES
        )
    return sha256(raw).hexdigest()


def iter_memory_files(desk_root: Path) -> list[tuple[str, Path, os.stat_result]]:
    """Return sorted (relpath, path, lstat_result) for valid operational memory files (strictly read-only)."""
    root = desk_root.absolute()
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return []
    found: list[tuple[str, Path, os.stat_result]] = []

    def _maybe_add(rel: str, p: Path) -> None:
        try:
            st = os.lstat(p)
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            return
        found.append((rel, p, st))

    mem_md = root / "MEMORY.md"
    if mem_md.exists():
        _maybe_add("MEMORY.md", mem_md)

    mem_dir = root / "memory"
    if mem_dir.exists() and not mem_dir.is_symlink() and mem_dir.is_dir():
        for child in sorted(mem_dir.iterdir(), key=lambda x: x.name):
            if child.name.startswith(".") or child.is_symlink():
                continue
            if child.is_file():
                try:
                    validate_daily_log_filename(child.name)
                except DomainRefused:
                    continue
                _maybe_add(f"memory/{child.name}", child)
            elif child.is_dir() and child.name in _MEMORY_SUBDIR_KINDS:
                sub = child.name
                for leaf in sorted(child.iterdir(), key=lambda x: x.name):
                    if (
                        leaf.name.startswith(".")
                        or leaf.is_symlink()
                        or not leaf.name.endswith(".md")
                    ):
                        continue
                    try:
                        validate_slug(leaf.name[:-3], "memory_slug")
                    except DomainRefused:
                        continue
                    _maybe_add(f"memory/{sub}/{leaf.name}", leaf)

    found.sort(key=lambda item: item[0])
    return found


def iter_mutable_memory_files(
    desk_root: Path,
) -> list[tuple[str, Path, os.stat_result]]:
    """Return sorted (relpath, path, lstat_result) for curated mutable memory only.

    Excludes append-only daily episodic logs (``memory/YYYY-MM-DD.md``) so long-running
    always-on operation (>256 days) never exhausts curated memory file quotas or bloats
    ``.harness/versions/`` snapshots.
    """
    return [
        (rel, path, st)
        for rel, path, st in iter_memory_files(desk_root)
        if rel == "MEMORY.md" or rel.count("/") == 2
    ]


def iter_episode_files(
    desk_root: Path,
) -> list[tuple[str, Path, os.stat_result]]:
    """Return sorted (relpath, path, lstat_result) for append-only daily episodic logs only."""
    return [
        (rel, path, st)
        for rel, path, st in iter_memory_files(desk_root)
        if rel != "MEMORY.md" and rel.count("/") == 1
    ]


def _prune_episode_logs_nolock(
    root: Path,
    *,
    keep_rel: str | None = None,
    max_files: int = EPISODE_MAX_FILES,
    max_bytes: int = EPISODE_TOTAL_MAX_BYTES,
    reserve_bytes: int = 0,
    adding_new_file: bool = False,
) -> tuple[int, int, int]:
    """Prune oldest (and any future-dated) daily logs outside keep_rel to satisfy episodic retention caps."""
    episodes = iter_episode_files(root)
    total_files = len(episodes)
    total_bytes = sum(st.st_size for _rel, _p, st in episodes)
    add_n = 1 if adding_new_file else 0
    if (total_files + add_n) <= max_files and (
        total_bytes + reserve_bytes
    ) <= max_bytes:
        return total_files, total_bytes, 0

    candidates = [e for e in episodes if e[0] != keep_rel]
    if keep_rel is not None:
        # Evict any future-dated anomalies first, then oldest chronological episodes.
        future = [e for e in candidates if e[0] > keep_rel]
        past = [e for e in candidates if e[0] < keep_rel]
        eviction_order = [*future, *past]
    else:
        eviction_order = candidates

    pruned = 0
    for _rel, path, st in eviction_order:
        if (total_files + add_n) <= max_files and (
            total_bytes + reserve_bytes
        ) <= max_bytes:
            break
        try:
            linfo = os.lstat(path)
            if not stat.S_ISLNK(linfo.st_mode) and stat.S_ISREG(linfo.st_mode):
                os.unlink(path)
                total_files -= 1
                total_bytes -= st.st_size
                pruned += 1
        except OSError:
            continue
    return total_files, total_bytes, pruned


def read_private_file(
    desk_root: Path,
    relpath: str,
    *,
    offset_line: int = 1,
    max_lines: int = 200,
    offset_char: int | None = None,
    max_chars: int | None = None,
    redact_restricted_episodes: bool = False,
    restricted_resource_refs: frozenset[str] = frozenset(),
    restricted_thread_keys: frozenset[str] = frozenset(),
    allowed_thread_key: str | None = None,
) -> dict[str, Any]:
    """Read a Desk file with line-based or bounded character-window pagination and full-file SHA-256."""
    norm, _kind = validate_memory_relpath(relpath, mode="read")
    if (
        isinstance(offset_line, bool)
        or not isinstance(offset_line, int)
        or offset_line < 1
    ):
        raise DomainRefused(f"offset_line must be an integer >= 1, got {offset_line!r}")
    if (
        isinstance(max_lines, bool)
        or not isinstance(max_lines, int)
        or not (1 <= max_lines <= READ_MAX_LINES)
    ):
        raise DomainRefused(
            f"max_lines must be an integer between 1 and {READ_MAX_LINES}, got {max_lines!r}"
        )
    use_char_window = offset_char is not None or max_chars is not None
    start_char = 0
    limit_chars = READ_MAX_CHARS
    if use_char_window:
        start_char = 0 if offset_char is None else offset_char
        limit_chars = READ_MAX_CHARS if max_chars is None else max_chars
        if (
            isinstance(start_char, bool)
            or not isinstance(start_char, int)
            or start_char < 0
        ):
            raise DomainRefused(
                f"offset_char must be an integer >= 0, got {offset_char!r}"
            )
        if (
            isinstance(limit_chars, bool)
            or not isinstance(limit_chars, int)
            or not (1 <= limit_chars <= READ_MAX_CHARS)
        ):
            raise DomainRefused(
                f"max_chars must be an integer between 1 and {READ_MAX_CHARS}, got {max_chars!r}"
            )
    max_read = _MAX_NON_MEMORY_READ_BYTES
    with desk_lock(desk_root):
        target = resolve_contained_path(desk_root, norm)
        raw, _st = _read_regular_bytes_nolock(target, label=norm, max_bytes=max_read)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DomainRefused(f"Desk file is not valid UTF-8: {norm}") from exc
    if _kind == "episode" and (
        redact_restricted_episodes or restricted_resource_refs or restricted_thread_keys
    ):
        text = redact_restricted_daily_episodes(
            text,
            restricted_resource_refs=restricted_resource_refs,
            restricted_thread_keys=restricted_thread_keys,
            allowed_thread_key=allowed_thread_key,
        )
    if use_char_window:
        total_chars = len(text)
        chunk = text[start_char : start_char + limit_chars]
        return {
            "path": norm,
            "content": chunk,
            "offset_char": start_char,
            "returned_chars": len(chunk),
            "total_chars": total_chars,
            "truncated": (start_char + len(chunk)) < total_chars,
            "sha256": sha256(raw).hexdigest(),
        }
    lines = text.splitlines()
    total_lines = len(lines)
    start_idx = offset_line - 1
    end_idx = start_idx + max_lines
    sliced = lines[start_idx:end_idx]
    return {
        "path": norm,
        "content": "\n".join(sliced),
        "offset_line": offset_line,
        "total_lines": total_lines,
        "truncated": end_idx < total_lines,
        "sha256": sha256(raw).hexdigest(),
    }


def write_private_file(
    desk_root: Path,
    relpath: str,
    content: str,
    *,
    mode: str = "replace",
    expected_sha256: str | None = None,
    scrub_fn: Callable[[str], tuple[str, int]] | None = None,
) -> dict[str, Any]:
    """Atomically write or append to an operational memory file with CAS, scrubbing, and quotas."""
    norm, _kind = validate_memory_relpath(relpath, mode="write")
    if mode not in ("replace", "append"):
        raise DomainRefused(
            f"Unsupported desk.write mode: {mode!r} (expected 'replace' or 'append')"
        )
    if not isinstance(content, str):
        raise DomainRefused("desk.write content must be a string")
    if expected_sha256 is not None and not isinstance(expected_sha256, str):
        raise DomainRefused("expected_sha256 must be a string or null")

    with desk_lock(desk_root):
        root = ensure_private_dir(desk_root)
        target = resolve_contained_path(root, norm)

        # (1) Check existing file state and expected_sha256 CAS / create-only guard.
        file_existed = False
        existing_bytes = b""
        try:
            linfo = os.lstat(target)
        except FileNotFoundError:
            linfo = None
        if linfo is not None:
            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
                raise DomainRefused(
                    f"Refused to write non-regular or symlink file: {norm}"
                )
            if linfo.st_nlink > 1:
                raise DomainRefused(f"Refused to write hard-linked file: {norm}")
            existing_bytes, _st = _read_regular_bytes_nolock(
                target, label=norm, max_bytes=_MAX_NON_MEMORY_READ_BYTES
            )
            file_existed = True
            existing_sha = sha256(existing_bytes).hexdigest()
            if expected_sha256 == "":
                raise ConflictRefused(
                    f"Create-only conflict: {norm} already exists (sha256={existing_sha})"
                )
            if expected_sha256 is not None and expected_sha256 != existing_sha:
                raise ConflictRefused(
                    f"CAS conflict on {norm}: expected sha256 {expected_sha256}, actual {existing_sha}"
                )
            if _kind == "episode" and mode != "append":
                raise AuthorizationRefused(
                    f"Daily episodic logs ({norm}) are append-only; use mode='append' instead of replacing existing entries."
                )
        else:
            if expected_sha256 is not None and expected_sha256 != "":
                raise ConflictRefused(
                    f"CAS conflict on {norm}: file does not exist (expected sha256 {expected_sha256})"
                )

        # (2) Strip invisible Unicode control chars, then run Vault secret scrubbing.
        sanitized = strip_invisible_control_chars(content)
        invisible_stripped = sanitized != content
        redacted_count = 0
        if scrub_fn is not None:
            scrubbed_text, redacted_count = scrub_fn(sanitized)
        else:
            scrubbed_text = sanitized
        scrubbed = redacted_count > 0 or invisible_stripped

        # (3) Compute candidate content.
        if mode == "append" and existing_bytes:
            try:
                existing_text = existing_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise DomainRefused(
                    f"Existing Desk file is not valid UTF-8: {norm}"
                ) from exc
            if existing_text and not existing_text.endswith("\n"):
                candidate_text = existing_text + "\n" + scrubbed_text
            else:
                candidate_text = existing_text + scrubbed_text
        else:
            candidate_text = scrubbed_text

        candidate_bytes = candidate_text.encode("utf-8")
        candidate_lines = count_lines(candidate_text)

        # (4) Enforce MEMORY.md hard caps (200 lines / 24_576 bytes).
        if norm == "MEMORY.md":
            if (
                candidate_lines > MEMORY_MD_MAX_LINES
                or len(candidate_bytes) > MEMORY_MD_MAX_BYTES
            ):
                raise DomainRefused(MEMORY_MD_CAP_ERROR)

        # (5) Enforce per-file (65_536 B) cap on all memory files, and file-count (256) /
        # total-size (4 MiB) quotas strictly on curated mutable memory (excluding append-only
        # memory/YYYY-MM-DD.md daily logs so multi-year always-on operation never bricks).
        if len(candidate_bytes) > MEMORY_FILE_MAX_BYTES:
            raise DomainRefused(
                f"Memory file {norm} exceeds {MEMORY_FILE_MAX_BYTES}-byte limit "
                f"({len(candidate_bytes)} bytes)"
            )

        if _kind != "episode":
            mutable_files = iter_mutable_memory_files(root)
            current_file_count = len(mutable_files)
            current_total_bytes = sum(st.st_size for _rel, _p, st in mutable_files)
            new_file_count = current_file_count + (0 if file_existed else 1)
            new_total_bytes = (
                current_total_bytes - len(existing_bytes) + len(candidate_bytes)
            )
            if not file_existed and new_file_count > MEMORY_MAX_FILES:
                raise DomainRefused(
                    f"Desk memory quota exceeded: maximum {MEMORY_MAX_FILES} curated files allowed"
                )
            if new_total_bytes > MEMORY_TOTAL_MAX_BYTES:
                raise DomainRefused(
                    f"Desk memory total size quota exceeded: maximum {MEMORY_TOTAL_MAX_BYTES} curated bytes allowed"
                )
        else:
            episode_files = iter_episode_files(root)
            ep_file_count = len(episode_files)
            ep_total_bytes = sum(st.st_size for _rel, _p, st in episode_files)
            new_ep_file_count = ep_file_count + (0 if file_existed else 1)
            new_ep_total_bytes = (
                ep_total_bytes - len(existing_bytes) + len(candidate_bytes)
            )
            if not file_existed and new_ep_file_count > EPISODE_MAX_FILES:
                raise DomainRefused(
                    f"Daily episodic log file quota exceeded: maximum {EPISODE_MAX_FILES} daily logs allowed"
                )
            if new_ep_total_bytes > EPISODE_TOTAL_MAX_BYTES:
                raise DomainRefused(
                    f"Daily episodic log total size quota exceeded: maximum {EPISODE_TOTAL_MAX_BYTES} bytes allowed"
                )

        # (6) Atomic 0o600 O_NOFOLLOW swap.
        _atomic_write_bytes_nolock(target, candidate_bytes, desk_root=root)

    return {
        "path": norm,
        "bytes": len(candidate_bytes),
        "lines": candidate_lines,
        "sha256": sha256(candidate_bytes).hexdigest(),
        "scrubbed": scrubbed,
        "redacted_count": redacted_count,
    }


def append_private_file(
    desk_root: Path,
    relpath: str,
    entry: str,
    *,
    cap_bytes: int = MEMORY_FILE_MAX_BYTES,
    cap_marker: str = DAILY_LOG_CAP_MARKER,
) -> dict[str, Any]:
    """Bounded atomic append for Zone 2 shift-end daily episodic logs (never exceeds cap_bytes)."""
    norm, _kind = validate_memory_relpath(relpath, mode="write")
    if not isinstance(entry, str):
        raise DomainRefused("Episodic entry must be a string")
    entry_bytes = entry.encode("utf-8")

    with desk_lock(desk_root):
        root = ensure_private_dir(desk_root)
        target = resolve_contained_path(root, norm)

        existing_bytes = b""
        try:
            linfo = os.lstat(target)
        except FileNotFoundError:
            linfo = None
        if linfo is not None:
            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
                raise DomainRefused(
                    f"Refused to append to non-regular or symlink file: {norm}"
                )
            if linfo.st_nlink > 1:
                raise DomainRefused(f"Refused to append to hard-linked file: {norm}")
            existing_bytes, _st = _read_regular_bytes_nolock(
                target, label=norm, max_bytes=max(cap_bytes, _MAX_NON_MEMORY_READ_BYTES)
            )

        needs_nl = bool(existing_bytes) and not existing_bytes.endswith(b"\n")
        sep = b"\n" if needs_nl else b""
        candidate_bytes = existing_bytes + sep + entry_bytes

        if len(candidate_bytes) <= cap_bytes:
            if _kind == "episode":
                delta_bytes = max(0, len(candidate_bytes) - len(existing_bytes))
                _prune_episode_logs_nolock(
                    root,
                    keep_rel=norm,
                    reserve_bytes=delta_bytes,
                    adding_new_file=(linfo is None),
                )
            _atomic_write_bytes_nolock(target, candidate_bytes, desk_root=root)
            return {
                "path": norm,
                "written": True,
                "cap_reached": False,
                "marker_written": False,
                "bytes": len(candidate_bytes),
                "sha256": sha256(candidate_bytes).hexdigest(),
            }

        marker_bytes = cap_marker.encode("utf-8")
        if marker_bytes not in existing_bytes:
            marker_candidate = existing_bytes + sep + marker_bytes
            if len(marker_candidate) <= cap_bytes:
                _atomic_write_bytes_nolock(target, marker_candidate, desk_root=root)
                return {
                    "path": norm,
                    "written": False,
                    "cap_reached": True,
                    "marker_written": True,
                    "bytes": len(marker_candidate),
                    "sha256": sha256(marker_candidate).hexdigest(),
                }

        return {
            "path": norm,
            "written": False,
            "cap_reached": True,
            "marker_written": False,
            "bytes": len(existing_bytes),
            "sha256": sha256(existing_bytes).hexdigest(),
        }


def delete_private_file(desk_root: Path, relpath: str) -> dict[str, Any]:
    """Delete a mutable operational memory file (topics, tasks, procedures only)."""
    norm, _kind = validate_memory_relpath(relpath, mode="delete")
    with desk_lock(desk_root):
        root = desk_root.absolute()
        target = resolve_contained_path(root, norm)
        try:
            linfo = os.lstat(target)
        except FileNotFoundError as exc:
            raise DomainRefused(f"File not found: {norm}") from exc
        if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
            raise DomainRefused(
                f"Refused to delete non-regular or symlink file: {norm}"
            )
        if linfo.st_nlink > 1:
            raise DomainRefused(f"Refused to delete hard-linked file: {norm}")
        os.unlink(target)
    return {"path": norm, "deleted": True}


def _extract_entry_summary(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#") or stripped == "---" or stripped.startswith("---"):
            continue
        return stripped[:120]
    return ""


def _normalize_list_prefix(prefix: str) -> str:
    if not isinstance(prefix, str):
        raise DomainRefused("desk.list prefix must be a string")
    raw = prefix.strip()
    if not raw:
        return ""
    if (
        "\x00" in raw
        or "\n" in raw
        or "\r" in raw
        or "\\" in raw
        or raw.startswith("/")
    ):
        raise DomainRefused(f"Invalid desk.list prefix: {prefix!r}")
    parts = [p for p in raw.split("/") if p != ""]
    if any(p in (".", "..") for p in parts):
        raise DomainRefused(f"Invalid desk.list prefix: {prefix!r}")
    return raw


def list_desk_tree(
    desk_root: Path,
    *,
    prefix: str = "",
    excluded_paths: frozenset[str] = frozenset(),
    redact_restricted_episodes: bool = False,
    restricted_resource_refs: frozenset[str] = frozenset(),
    restricted_thread_keys: frozenset[str] = frozenset(),
    allowed_thread_key: str | None = None,
) -> dict[str, Any]:
    """List MEMORY.md, memory/**, skills/*/SKILL.md, and .harness/logs/** filtered by prefix and audience."""
    clean_prefix = _normalize_list_prefix(prefix)
    root = desk_root.absolute()
    entries: list[dict[str, Any]] = []
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return {"entries": [], "total_files": 0, "total_bytes": 0}

    candidates: list[tuple[str, str, Path]] = []

    with desk_lock(root):
        for rel, path, _st in iter_memory_files(root):
            _norm, kind = validate_memory_relpath(rel, mode="read")
            candidates.append((rel, kind, path))

        skills_dir = root / "skills"
        if skills_dir.exists() and not skills_dir.is_symlink() and skills_dir.is_dir():
            for child in sorted(skills_dir.iterdir(), key=lambda x: x.name):
                if (
                    child.name.startswith(".")
                    or child.is_symlink()
                    or not child.is_dir()
                ):
                    continue
                try:
                    validate_slug(child.name, "skill_slug")
                except DomainRefused:
                    continue
                skill_md = child / "SKILL.md"
                if skill_md.exists() and not skill_md.is_symlink():
                    candidates.append(
                        (f"skills/{child.name}/SKILL.md", "skill", skill_md)
                    )

        logs_dir = root / ".harness" / "logs"
        if logs_dir.exists() and not logs_dir.is_symlink() and logs_dir.is_dir():
            for run_dir in sorted(logs_dir.iterdir(), key=lambda x: x.name):
                if (
                    run_dir.name.startswith(".")
                    or run_dir.is_symlink()
                    or not run_dir.is_dir()
                ):
                    continue
                try:
                    validate_safe_name(run_dir.name, "run_id")
                except DomainRefused:
                    continue
                for log_file in sorted(run_dir.iterdir(), key=lambda x: x.name):
                    if (
                        log_file.name.startswith(".")
                        or log_file.is_symlink()
                        or not log_file.name.endswith(".txt")
                    ):
                        continue
                    try:
                        validate_safe_name(log_file.name[:-4], "call_id")
                    except DomainRefused:
                        continue
                    candidates.append(
                        (
                            f".harness/logs/{run_dir.name}/{log_file.name}",
                            "log",
                            log_file,
                        )
                    )

        candidates.sort(key=lambda item: item[0])
        for rel, kind, path in candidates:
            if clean_prefix and not rel.startswith(clean_prefix):
                continue
            if rel in excluded_paths:
                continue
            try:
                raw, st = _read_regular_bytes_nolock(
                    path, label=rel, max_bytes=_MAX_NON_MEMORY_READ_BYTES
                )
            except DomainRefused:
                continue
            if kind == "log":
                line_count = raw.count(b"\n") + (
                    1 if raw and not raw.endswith(b"\n") else 0
                )
                preview_text = raw[:4096].decode("utf-8", errors="replace")
                summary_text = _extract_entry_summary(preview_text)
            else:
                text = raw.decode("utf-8", errors="replace")
                if kind == "episode" and (
                    redact_restricted_episodes
                    or restricted_resource_refs
                    or restricted_thread_keys
                ):
                    text = redact_restricted_daily_episodes(
                        text,
                        restricted_resource_refs=restricted_resource_refs,
                        restricted_thread_keys=restricted_thread_keys,
                        allowed_thread_key=allowed_thread_key,
                    )
                line_count = count_lines(text)
                summary_text = _extract_entry_summary(text)
            entries.append(
                {
                    "path": rel,
                    "kind": kind,
                    "bytes": len(raw),
                    "lines": line_count,
                    "modified_at_ns": int(st.st_mtime_ns),
                    "summary": summary_text,
                }
            )

    return {
        "entries": entries,
        "total_files": len(entries),
        "total_bytes": sum(int(e["bytes"]) for e in entries),
    }


_MUTABLE_MEMORY_SUBDIRS = ("topics", "tasks", "procedures")
_PENDING_COMMIT_FILENAME = "pending_commit.json"
_LAST_ROLLBACK_RECEIPT_FILENAME = "last_rollback_receipt.json"
_ACTIVE_RESTRICTED_SHIFT_FILENAME = "active_restricted_shift.json"


def _list_legacy_version_ids_nolock(root: Path) -> list[str]:
    """Return completed pre-Git snapshot IDs under .harness/versions/<version_id>/ newest-first."""
    versions_root = root / ".harness" / "versions"
    if not versions_root.is_dir() or versions_root.is_symlink():
        return []
    entries: list[tuple[int, str]] = []
    for child in versions_root.iterdir():
        if child.is_symlink() or not child.is_dir() or child.name.startswith("."):
            continue
        try:
            clean = validate_safe_name(child.name, "version_id")
        except DomainRefused:
            continue
        try:
            mtime = int(child.stat().st_mtime_ns)
        except OSError:
            mtime = 0
        entries.append((mtime, clean))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [ver for _mtime, ver in entries]


def _has_legacy_version_dir_nolock(root: Path, version_id: str) -> bool:
    try:
        clean = validate_safe_name(version_id, "version_id")
        target = resolve_contained_path(root, f".harness/versions/{clean}")
    except DomainRefused:
        return False
    versions_root = root / ".harness" / "versions"
    return (
        versions_root.is_dir()
        and not versions_root.is_symlink()
        and target.is_dir()
        and not target.is_symlink()
    )


def list_memory_version_ids(desk_root: Path, *, limit: int = 10) -> list[str]:
    """Return non-sensitive Dream/rollback snapshot version IDs (Desk Git tags + legacy .harness/versions/) newest-first."""
    root = desk_root.absolute()
    if not root.is_dir() or root.is_symlink():
        return []
    cap = max(1, min(50, int(limit)))
    with desk_lock(root):
        git_ids = git_helper.list_desk_snapshot_ids(root, limit=cap)
        legacy_ids = _list_legacy_version_ids_nolock(root)
    merged: list[str] = []
    seen: set[str] = set()
    for vid in (*git_ids, *legacy_ids):
        if vid not in seen:
            seen.add(vid)
            merged.append(vid)
            if len(merged) >= cap:
                break
    return merged


def _iter_mutable_relpaths_nolock(base_dir: Path) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    mem_md = base_dir / "MEMORY.md"
    if mem_md.exists() and not mem_md.is_symlink() and mem_md.is_file():
        out.append(("MEMORY.md", mem_md))
    for sub in _MUTABLE_MEMORY_SUBDIRS:
        sub_dir = base_dir / "memory" / sub
        if not sub_dir.is_dir() or sub_dir.is_symlink():
            continue
        for child in sorted(sub_dir.iterdir(), key=lambda p: p.name):
            if (
                child.is_symlink()
                or not child.is_file()
                or not child.name.endswith(".md")
            ):
                continue
            out.append((f"memory/{sub}/{child.name}", child))
    return out


def create_memory_snapshot_nolock(
    desk_root: Path,
    version_id: str,
    *,
    tag_prefix: str = "snapshot",
    message: str | None = None,
    author_name: str = "Sourdough",
    author_email: str = "sourdough@company.local",
) -> str:
    """Commit current Desk state to Desk Git and tag HEAD as `<tag_prefix>/<version_id>`."""
    clean_ver = validate_safe_name(version_id, "version_id")
    clean_tag = git_helper.validate_git_ref(
        f"{tag_prefix}/{clean_ver}", label="git_tag"
    )
    _recover_stale_restricted_shift_nolock(desk_root)
    scoped_paths = frozenset(read_scope_manifest(desk_root).keys())
    sha = git_helper.commit_desk_snapshot(
        desk_root,
        message=message or f"desk: {tag_prefix} {clean_ver}",
        author_name=author_name,
        author_email=author_email,
        tag=clean_tag,
        excluded_paths=scoped_paths,
    )
    assert sha is not None
    return sha


def restore_memory_from_git_ref_nolock(root: Path, target_ref: str) -> list[str]:
    """Restore company-scoped curated memory (MEMORY.md, memory/{topics,tasks,procedures}/) from a Desk Git ref."""
    scoped_paths = frozenset(read_scope_manifest(root).keys())
    _sha, backup_files = git_helper.read_tree_curated_files(
        root, target_ref, excluded_paths=scoped_paths
    )

    live_before = {rel for rel, _p in _iter_mutable_relpaths_nolock(root)}
    for rel, content in sorted(backup_files.items()):
        dest = resolve_contained_path(root, rel)
        ensure_private_dir(dest.parent, root_boundary=root)
        write_text_atomic(root, dest, content)

    for rel in sorted(live_before):
        if rel == "MEMORY.md" or rel in backup_files or rel in scoped_paths:
            continue
        if any(rel.startswith(f"memory/{sub}/") for sub in _MUTABLE_MEMORY_SUBDIRS):
            dest = resolve_contained_path(root, rel)
            if dest.exists() and not dest.is_symlink() and dest.is_file():
                dest.unlink()

    if "MEMORY.md" not in backup_files:
        mem_path = root / "MEMORY.md"
        if mem_path.exists() and not mem_path.is_symlink() and mem_path.is_file():
            write_text_atomic(root, mem_path, "")

    return sorted(backup_files.keys())


def _pending_commit_path(root: Path) -> Path:
    return root / ".harness" / _PENDING_COMMIT_FILENAME


def _legacy_pending_commit_path(root: Path) -> Path:
    return root / ".harness" / "versions" / _PENDING_COMMIT_FILENAME


def _rollback_receipt_path(root: Path) -> Path:
    return root / ".harness" / _LAST_ROLLBACK_RECEIPT_FILENAME


def _legacy_rollback_receipt_path(root: Path) -> Path:
    return root / ".harness" / "versions" / _LAST_ROLLBACK_RECEIPT_FILENAME


def _active_restricted_shift_path(root: Path) -> Path:
    return root / ".harness" / _ACTIVE_RESTRICTED_SHIFT_FILENAME


def _restore_legacy_version_dir_nolock(root: Path, version_id: str) -> list[str]:
    """One-time crash recovery for pre-Git .harness/versions/<version_id>/ snapshots."""
    clean_ver = validate_safe_name(version_id, "version_id")
    versions_root = root / ".harness" / "versions"
    target_ver_dir = resolve_contained_path(root, f".harness/versions/{clean_ver}")
    if (
        not versions_root.is_dir()
        or versions_root.is_symlink()
        or not target_ver_dir.is_dir()
        or target_ver_dir.is_symlink()
    ):
        raise DomainRefused(f"Unknown Dream memory snapshot version: {clean_ver!r}")
    scoped_paths = frozenset(read_scope_manifest(root).keys())
    backup_files: dict[str, str] = {}
    for rel, path in _iter_mutable_relpaths_nolock(target_ver_dir):
        if rel in scoped_paths:
            continue
        backup_files[rel] = read_text_strict(root, path, label=rel)
    live_before = {rel for rel, _p in _iter_mutable_relpaths_nolock(root)}
    for rel, content in sorted(backup_files.items()):
        dest = resolve_contained_path(root, rel)
        ensure_private_dir(dest.parent, root_boundary=root)
        write_text_atomic(root, dest, content)
    for rel in sorted(live_before):
        if rel == "MEMORY.md" or rel in backup_files or rel in scoped_paths:
            continue
        if any(rel.startswith(f"memory/{sub}/") for sub in _MUTABLE_MEMORY_SUBDIRS):
            dest = resolve_contained_path(root, rel)
            if dest.exists() and not dest.is_symlink() and dest.is_file():
                dest.unlink()
    if "MEMORY.md" not in backup_files:
        mem_path = root / "MEMORY.md"
        if mem_path.exists() and not mem_path.is_symlink() and mem_path.is_file():
            write_text_atomic(root, mem_path, "")
    return sorted(backup_files.keys())


def _recover_pending_commit_nolock(root: Path) -> str | None:
    """Restore pre-commit snapshot (Desk Git or legacy .harness/versions/) if an interrupted commit left a pending journal."""
    marker = _pending_commit_path(root)
    is_legacy = False
    if not marker.exists() or marker.is_symlink() or not marker.is_file():
        legacy_marker = _legacy_pending_commit_path(root)
        if (
            not legacy_marker.exists()
            or legacy_marker.is_symlink()
            or not legacy_marker.is_file()
        ):
            return None
        marker = legacy_marker
        is_legacy = True
    try:
        raw_m = read_text_strict(root, marker, label=_PENDING_COMMIT_FILENAME)
        parsed_m = json.loads(raw_m)
        pend_ver = (
            str(parsed_m.get("version_id") or "").strip()
            if isinstance(parsed_m, Mapping)
            else ""
        )
    except (DomainRefused, OSError, json.JSONDecodeError):
        try:
            if marker.exists() and not marker.is_symlink():
                marker.unlink()
        except OSError:
            pass
        return None

    if not pend_ver:
        try:
            if marker.exists() and not marker.is_symlink():
                marker.unlink()
        except OSError:
            pass
        return None

    if is_legacy:
        _restore_legacy_version_dir_nolock(root, pend_ver)
    else:
        restore_memory_from_git_ref_nolock(root, pend_ver)
    try:
        if marker.exists() and not marker.is_symlink():
            marker.unlink()
    except OSError:
        pass
    return pend_ver


def recover_pending_memory_commit(desk_root: Path) -> str | None:
    """Acquire desk_lock and recover any interrupted Dream or rollback pending journal (Git or legacy)."""
    root = desk_root.absolute()
    if (
        not _pending_commit_path(root).exists()
        and not _legacy_pending_commit_path(root).exists()
    ):
        return None
    with desk_lock(root):
        return _recover_pending_commit_nolock(root)


def _read_rollback_receipt_at(root: Path, receipt_path: Path) -> dict[str, Any] | None:
    if (
        not receipt_path.exists()
        or receipt_path.is_symlink()
        or not receipt_path.is_file()
    ):
        return None
    try:
        raw = read_text_strict(
            root, receipt_path, label=_LAST_ROLLBACK_RECEIPT_FILENAME
        )
        parsed = json.loads(raw)
        return dict(parsed) if isinstance(parsed, Mapping) else None
    except (DomainRefused, OSError, json.JSONDecodeError):
        return None


def read_last_rollback_receipt(desk_root: Path) -> dict[str, Any] | None:
    """Read the durable rollback completion record from .harness/ (falling back to legacy .harness/versions/)."""
    root = desk_root.absolute()
    for receipt_path in (
        _rollback_receipt_path(root),
        _legacy_rollback_receipt_path(root),
    ):
        parsed = _read_rollback_receipt_at(root, receipt_path)
        if parsed is not None:
            return parsed
    return None


def clear_last_rollback_receipt(desk_root: Path, *, call_id: str | None = None) -> None:
    """Remove durable rollback completion records (new and legacy locations; optionally matching call_id)."""
    root = desk_root.absolute()
    candidates = (
        _rollback_receipt_path(root),
        _legacy_rollback_receipt_path(root),
    )
    if not any(p.exists() and not p.is_symlink() for p in candidates):
        return
    with desk_lock(root):
        for receipt_path in candidates:
            if not receipt_path.exists() or receipt_path.is_symlink():
                continue
            if call_id is not None:
                existing = _read_rollback_receipt_at(root, receipt_path)
                if (
                    existing is not None
                    and str(existing.get("call_id") or "") != call_id
                ):
                    continue
            try:
                receipt_path.unlink()
            except OSError:
                pass


def mark_restricted_shift_live(desk_root: Path, run_id: str) -> None:
    """Mark a restricted shift as actively executing on a live worker thread in this process."""
    key = (str(desk_root.resolve()), str(run_id))
    with _LIVE_RESTRICTED_SHIFTS_LOCK:
        _LIVE_RESTRICTED_SHIFTS.add(key)


def unmark_restricted_shift_live(desk_root: Path, run_id: str) -> None:
    """Unmark a restricted shift once its execution thread exits."""
    key = (str(desk_root.resolve()), str(run_id))
    with _LIVE_RESTRICTED_SHIFTS_LOCK:
        _LIVE_RESTRICTED_SHIFTS.discard(key)


def _is_restricted_shift_guard_live(root: Path, stale: Mapping[str, Any]) -> bool:
    run_id = str(stale.get("run_id") or "").strip()
    if not run_id:
        return False
    guard_pid = stale.get("pid")
    if isinstance(guard_pid, int) and guard_pid != os.getpid():
        return False
    key = (str(root.resolve()), run_id)
    with _LIVE_RESTRICTED_SHIFTS_LOCK:
        return key in _LIVE_RESTRICTED_SHIFTS


def _recover_stale_restricted_shift_nolock(
    root: Path,
    *,
    scrub_fn: Callable[[str], str] | None = None,
) -> list[str]:
    """Recover any unfinalized members-only shift left by a crash (strictly preserving live in-flight guards)."""
    stale = read_active_restricted_shift_guard(root)
    if stale is None:
        return []
    if _is_restricted_shift_guard_live(root, stale):
        return []
    stale_tk = str(stale.get("scope_thread_key") or "").strip()
    raw_digests = stale.get("pre_shift_digests")
    stale_digests: Mapping[str, str] = (
        {str(k): str(v) for k, v in raw_digests.items()}
        if isinstance(raw_digests, Mapping)
        else {}
    )
    effective_scrub = scrub_fn or (lambda s: scrub_secret_patterns_with_count(s)[0])
    recovered: list[str] = []
    if stale_tk:
        try:
            clean_tk = validate_safe_name(stale_tk, "scope_thread_key")
        except DomainRefused:
            clean_tk = ""
        if clean_tk:
            # Quarantine any non-canonical files left under memory/ by the crashed restricted shift.
            mem_dir = root / "memory"
            if mem_dir.is_dir() and not mem_dir.is_symlink():
                for dirpath, dirnames, filenames in os.walk(mem_dir, followlinks=False):
                    dp = Path(dirpath)
                    dirnames[:] = [
                        d for d in sorted(dirnames) if not (dp / d).is_symlink()
                    ]
                    for fname in sorted(filenames):
                        fpath = dp / fname
                        rel = fpath.relative_to(root).as_posix()
                        is_canon = False
                        if (
                            not fpath.is_symlink()
                            and fpath.is_file()
                            and fname.endswith(".md")
                        ):
                            try:
                                validate_memory_relpath(rel, mode="read")
                                is_canon = True
                            except DomainRefused:
                                is_canon = False
                        if not is_canon:
                            _quarantine_file_nolock(root, fpath, rel)
            existing_manifest = read_scope_manifest(root)
            for rel, path, _st in iter_memory_files(root):
                if rel == "MEMORY.md" or not any(
                    rel.startswith(f"memory/{sub}/") for sub in _MUTABLE_MEMORY_SUBDIRS
                ):
                    continue
                cur_digest = _sha256_regular_file_nolock(path)
                if rel not in stale_digests or cur_digest != stale_digests[rel]:
                    if (
                        rel not in existing_manifest
                        or existing_manifest[rel] == clean_tk
                    ):
                        record_file_scope(root, rel, clean_tk)
                        recovered.append(rel)
                    try:
                        raw_txt = read_text_strict(root, path, label=rel)
                    except DomainRefused:
                        _quarantine_file_nolock(root, path, rel)
                        continue
                    cleaned_txt = effective_scrub(raw_txt)
                    if cleaned_txt != raw_txt:
                        write_text_atomic(root, path, cleaned_txt)
                    if (root / ".git").is_dir():
                        git_helper.run_git(
                            root,
                            "rm",
                            "--cached",
                            "--ignore-unmatch",
                            "--",
                            rel,
                            check=False,
                        )
    _clear_active_restricted_shift_nolock(root)
    return recovered


def recover_stale_restricted_shift_guard(
    desk_root: Path,
    *,
    scrub_fn: Callable[[str], str] | None = None,
) -> list[str]:
    """Recover, scrub, and scope any unfinalized native writes from a crashed prior members-only shift."""
    root = desk_root.absolute()
    if not _active_restricted_shift_path(root).exists():
        return []
    with desk_lock(root):
        return _recover_stale_restricted_shift_nolock(root, scrub_fn=scrub_fn)


def begin_restricted_shift_guard(
    desk_root: Path,
    *,
    run_id: str,
    scope_thread_key: str,
    pre_shift_digests: Mapping[str, str],
) -> None:
    """Record pre-shift curated-memory digests before a members-only shift (recovering any crashed prior guard first)."""
    clean_tk = validate_safe_name(scope_thread_key, "scope_thread_key")
    root = desk_root.absolute()
    guard_path = _active_restricted_shift_path(root)
    with desk_lock(root):
        _recover_stale_restricted_shift_nolock(root)
        payload = {
            "run_id": str(run_id),
            "pid": os.getpid(),
            "scope_thread_key": clean_tk,
            "pre_shift_digests": {str(k): str(v) for k, v in pre_shift_digests.items()},
        }
        _atomic_write_bytes_nolock(
            guard_path,
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"),
            desk_root=root,
        )


def read_active_restricted_shift_guard(desk_root: Path) -> dict[str, Any] | None:
    """Return active/unfinalized members-only shift guard metadata if present under .harness/."""
    root = desk_root.absolute()
    guard_path = _active_restricted_shift_path(root)
    if not guard_path.exists() or guard_path.is_symlink() or not guard_path.is_file():
        return None
    try:
        raw = read_text_strict(
            root, guard_path, label=_ACTIVE_RESTRICTED_SHIFT_FILENAME
        )
        parsed = json.loads(raw)
        if not isinstance(parsed, Mapping):
            return None
        return dict(parsed)
    except (DomainRefused, OSError, json.JSONDecodeError):
        return None


def _clear_active_restricted_shift_nolock(
    root: Path, *, run_id: str | None = None
) -> None:
    guard_path = _active_restricted_shift_path(root)
    if not guard_path.exists() or guard_path.is_symlink():
        return
    if run_id is not None:
        existing = read_active_restricted_shift_guard(root)
        if existing is not None and str(existing.get("run_id") or "") != run_id:
            return
    try:
        guard_path.unlink()
    except OSError:
        pass


def clear_active_restricted_shift_guard(
    desk_root: Path, *, run_id: str | None = None
) -> None:
    """Remove the active members-only shift guard under desk_lock."""
    root = desk_root.absolute()
    guard_path = _active_restricted_shift_path(root)
    if not guard_path.exists() or guard_path.is_symlink():
        return
    with desk_lock(root):
        _clear_active_restricted_shift_nolock(root, run_id=run_id)


def rollback_memory_snapshot(
    desk_root: Path,
    version_id: str,
    *,
    call_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Atomically restore company-scoped curated memory from a Desk Git tag or commit SHA."""
    clean_ver = git_helper.validate_git_ref(version_id, label="version_id")
    clean_call_id = (
        str(call_id).strip() if isinstance(call_id, str) and call_id.strip() else None
    )
    root = desk_root.absolute()
    ts = now_ns if now_ns is not None else time_ns()
    pre_id = validate_safe_name(f"{ts}_pre_rollback"[:64], "version_id")
    marker = _pending_commit_path(root)
    receipt_path = _rollback_receipt_path(root)

    with desk_lock(root):
        _recover_pending_commit_nolock(root)
        _recover_stale_restricted_shift_nolock(root)

        target_sha = git_helper.resolve_desk_git_ref(root, clean_ver)
        is_legacy_target = False
        if target_sha is None:
            if _has_legacy_version_dir_nolock(root, clean_ver):
                is_legacy_target = True
            else:
                raise DomainRefused(
                    f"Unknown Dream memory snapshot version: {clean_ver!r}"
                )

        create_memory_snapshot_nolock(
            root,
            pre_id,
            tag_prefix="snapshot",
            message=f"desk: pre-rollback snapshot ({pre_id})",
        )
        ensure_private_dir(root / ".harness", root_boundary=root)
        write_text_atomic(
            root,
            marker,
            json.dumps(
                {
                    "version_id": pre_id,
                    "operation": "rollback",
                    "target_version_id": clean_ver,
                    "call_id": clean_call_id,
                    "started_at_ns": int(ts),
                },
                sort_keys=True,
            ),
        )
        try:
            if is_legacy_target:
                restored = _restore_legacy_version_dir_nolock(root, clean_ver)
            else:
                assert target_sha is not None
                restored = restore_memory_from_git_ref_nolock(root, target_sha)
            scoped_ex = frozenset(read_scope_manifest(root).keys())
            rollback_commit = git_helper.commit_desk_snapshot(
                root,
                message=f"rollback: restore memory to {clean_ver}",
                excluded_paths=scoped_ex,
            )
            if target_sha is None:
                target_sha = rollback_commit or f"legacy:{clean_ver}"
            state = read_dream_state(root)
            state["last_version_id"] = clean_ver
            write_dream_state(root, state)
            if clean_call_id is not None:
                write_text_atomic(
                    root,
                    receipt_path,
                    json.dumps(
                        {
                            "call_id": clean_call_id,
                            "version_id": clean_ver,
                            "pre_rollback_version_id": pre_id,
                            "restored_file_count": len(restored),
                            "completed_at_ns": int(ts),
                        },
                        sort_keys=True,
                    ),
                )
            try:
                if marker.exists() and not marker.is_symlink():
                    marker.unlink()
            except OSError:
                pass
        except BaseException:
            try:
                restore_memory_from_git_ref_nolock(root, pre_id)
                if marker.exists() and not marker.is_symlink():
                    marker.unlink()
            except Exception:  # noqa: BLE001
                pass
            raise

    return {
        "version_id": clean_ver,
        "target_commit": target_sha,
        "pre_rollback_version_id": pre_id,
        "restored_files": restored,
    }


def _truncate_memory_md_text(text: str) -> tuple[str, bool]:
    lines = text.splitlines()
    raw_bytes = text.encode("utf-8")
    if len(lines) <= MEMORY_MD_MAX_LINES and len(raw_bytes) <= MEMORY_MD_MAX_BYTES:
        return text, False
    # Reserve 1 byte for the trailing newline so finalized MEMORY.md is strictly <= MEMORY_MD_MAX_BYTES.
    budget = MEMORY_MD_MAX_BYTES - 1
    kept: list[str] = []
    used = 0
    for line in lines[:MEMORY_MD_MAX_LINES]:
        sep = 1 if kept else 0
        lb = line.encode("utf-8")
        if used + sep + len(lb) <= budget:
            kept.append(line)
            used += sep + len(lb)
        else:
            rem = budget - used - sep
            if rem > 0:
                part = lb[:rem].decode("utf-8", errors="ignore")
                if part:
                    kept.append(part)
            break
    if not kept:
        return "", True
    return "\n".join(kept) + "\n", True


def _sha256_regular_file_nolock(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return None
    h = sha256()
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            h.update(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    return h.hexdigest()


def _read_bounded_prefix_lossy_nolock(path: Path, *, max_bytes: int = 262_144) -> str:
    """Read up to max_bytes from a regular file via O_NOFOLLOW (for oversized MEMORY.md recovery)."""
    fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise DomainRefused("MEMORY.md must be a non-hardlinked regular file")
        chunks: list[bytes] = []
        remaining = max_bytes
        while remaining > 0:
            block = os.read(fd, min(65_536, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _prune_quarantine_nolock(root: Path) -> int:
    """Enforce strict byte & file caps on .harness/quarantine/ so invalid native writes can never exhaust disk."""
    q_dir = root / ".harness" / "quarantine"
    if not q_dir.exists() or q_dir.is_symlink() or not q_dir.is_dir():
        return 0
    pruned = 0
    entries: list[tuple[int, str, Path, int]] = []
    for child in q_dir.iterdir():
        try:
            st = os.lstat(child)
        except OSError:
            continue
        if (
            stat.S_ISLNK(st.st_mode)
            or not stat.S_ISREG(st.st_mode)
            or st.st_size > QUARANTINE_MAX_FILE_BYTES
        ):
            try:
                if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                pruned += 1
            except OSError:
                pass
            continue
        entries.append((int(st.st_mtime_ns), child.name, child, int(st.st_size)))

    # Keep newest entries within QUARANTINE_MAX_DESK_FILES and QUARANTINE_MAX_DESK_BYTES.
    entries.sort(key=lambda e: (e[0], e[1]), reverse=True)
    kept_files = 0
    kept_bytes = 0
    for _mtime, _name, fp, size in entries:
        if (
            kept_files < QUARANTINE_MAX_DESK_FILES
            and kept_bytes + size <= QUARANTINE_MAX_DESK_BYTES
        ):
            kept_files += 1
            kept_bytes += size
        else:
            try:
                fp.unlink(missing_ok=True)
                pruned += 1
            except OSError:
                pass
    return pruned


def _quarantine_file_nolock(root: Path, path: Path, rel: str) -> None:
    """Remove an invalid/unreadable/non-md file from memory/, deleting oversized blobs immediately and bounding .harness/quarantine/."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISREG(st.st_mode)
        or st.st_size > QUARANTINE_MAX_FILE_BYTES
    ):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    q_dir = ensure_private_dir(root / ".harness" / "quarantine", root_boundary=root)
    safe_base = re.sub(r"[^A-Za-z0-9._-]+", "_", rel)[:80] or "file"
    dest = q_dir / f"{time_ns()}_{safe_base}"
    try:
        os.replace(path, dest)
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
    except OSError:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    _prune_quarantine_nolock(root)


def snapshot_memory_digests(desk_root: Path) -> dict[str, str]:
    """Capture current Desk memory relative paths and SHA-256 digests before a shift starts."""
    root = desk_root.absolute()
    if not root.is_dir() or root.is_symlink():
        return {}
    out: dict[str, str] = {}
    with desk_lock(root):
        for rel, path, _st in iter_memory_files(root):
            digest = _sha256_regular_file_nolock(path)
            if digest is not None:
                out[rel] = digest
    return out


def snapshot_memory_relpaths(desk_root: Path) -> set[str]:
    """Capture current Desk memory relative paths before a shift starts."""
    return set(snapshot_memory_digests(desk_root).keys())


def reclaim_excess_native_writes(
    desk_root: Path,
    *,
    pre_shift_digests: Mapping[str, str] | None = None,
    scratch_dir: Path | None = None,
) -> list[str]:
    """Reclaim oversized, non-canonical, or over-quota native writes BEFORE SQLite settlement so disk cannot fill up."""
    root = desk_root.absolute()
    if not root.is_dir() or root.is_symlink():
        return []
    reclaimed: list[str] = []
    with desk_lock(root):
        mem_dir = root / "memory"
        if mem_dir.is_dir() and not mem_dir.is_symlink():
            canonical_dirs = {mem_dir} | {
                mem_dir / sub for sub in _MUTABLE_MEMORY_SUBDIRS
            }
            non_canonical_dirs: list[Path] = []
            for dirpath, dirnames, filenames in os.walk(mem_dir, followlinks=False):
                dp = Path(dirpath)
                if dp not in canonical_dirs:
                    non_canonical_dirs.append(dp)
                kept_dirs: list[str] = []
                for dname in sorted(dirnames):
                    sub = dp / dname
                    if sub.is_symlink():
                        sub.unlink(missing_ok=True)
                    else:
                        kept_dirs.append(dname)
                dirnames[:] = kept_dirs
                for fname in sorted(filenames):
                    fpath = dp / fname
                    rel = fpath.relative_to(root).as_posix()
                    try:
                        st = os.lstat(fpath)
                    except OSError:
                        continue
                    is_canon = False
                    if (
                        not stat.S_ISLNK(st.st_mode)
                        and stat.S_ISREG(st.st_mode)
                        and fname.endswith(".md")
                    ):
                        try:
                            validate_memory_relpath(rel, mode="read")
                            is_canon = True
                        except DomainRefused:
                            is_canon = False
                    is_curated_subdir = any(
                        rel.startswith(f"memory/{sub}/")
                        for sub in _MUTABLE_MEMORY_SUBDIRS
                    )
                    if not is_canon or (
                        is_curated_subdir and st.st_size > MEMORY_FILE_MAX_BYTES
                    ):
                        _quarantine_file_nolock(root, fpath, rel)
                        reclaimed.append(rel)
            for stray_dir in reversed(non_canonical_dirs):
                try:
                    stray_dir.rmdir()
                except OSError:
                    pass

        mutable_entries = iter_mutable_memory_files(root)
        cur_count = len(mutable_entries)
        cur_bytes = sum(int(st.st_size) for _r, _p, st in mutable_entries)
        if cur_count > MEMORY_MAX_FILES or cur_bytes > MEMORY_TOTAL_MAX_BYTES:
            existing_scoped = frozenset(read_scope_manifest(root).keys())
            candidates: list[tuple[int, int, str, Path, int]] = []
            for rel, path, st in mutable_entries:
                if rel == "MEMORY.md":
                    continue
                size = int(st.st_size)
                if pre_shift_digests is not None and rel not in pre_shift_digests:
                    tier = 0
                elif (
                    pre_shift_digests is not None
                    and rel in pre_shift_digests
                    and _sha256_regular_file_nolock(path) != pre_shift_digests[rel]
                ):
                    tier = 1
                elif rel not in existing_scoped:
                    tier = 2
                else:
                    tier = 3
                candidates.append((tier, size, rel, path, size))
            candidates.sort(key=lambda c: c[2], reverse=True)
            candidates.sort(key=lambda c: (c[0], -c[1]))
            for _tier, _sz, rel, path, size in candidates:
                if (
                    cur_count <= MEMORY_MAX_FILES
                    and cur_bytes <= MEMORY_TOTAL_MAX_BYTES
                ):
                    break
                _quarantine_file_nolock(root, path, rel)
                reclaimed.append(rel)
                cur_count -= 1
                cur_bytes = max(0, cur_bytes - size)

        if scratch_dir is not None:
            try:
                resolved_scratch = scratch_dir.resolve()
                resolved_scratch.relative_to((root / ".harness" / "scratch").resolve())
                if resolved_scratch.is_dir() and not resolved_scratch.is_symlink():
                    shutil.rmtree(resolved_scratch, ignore_errors=True)
            except (ValueError, OSError):
                pass
        _prune_quarantine_nolock(root)
    return reclaimed


def finalize_native_desk_writes(
    desk_root: Path,
    *,
    scrub_fn: Callable[[str], str],
    agent_id: str,
    display_name: str,
    shift_label: str,
    pre_shift_files: set[str] | frozenset[str] | None = None,
    pre_shift_digests: Mapping[str, str] | None = None,
    restricted_scope_thread_key: str | None = None,
) -> dict[str, Any]:
    """Zone 2 post-shift Desk finalizer: scrub secrets, cap MEMORY.md, quarantine invalid files, tag scopes, commit Desk Git."""
    root = desk_root.absolute()
    scrubbed_files: list[str] = []
    capped_memory_md = False
    newly_scoped_files: list[str] = []
    quarantined_files: list[str] = []
    author_email = (
        f"{agent_id}@company.local" if agent_id else "sourdough@company.local"
    )
    author_name = (display_name or agent_id or "Sourdough").strip()

    with desk_lock(root):
        # 0. Capture pre-scrub digests BEFORE any finalizer-owned scrubbing/capping rewrites so we never
        # mistake finalizer transformations for native agent writes (preserving other channels' ownership!).
        pre_scrub_digests: dict[str, str] = {}
        for rel_d, p_d, _st_d in iter_memory_files(root):
            dg = _sha256_regular_file_nolock(p_d)
            if dg is not None:
                pre_scrub_digests[rel_d] = dg

        # 1. Validate/scrub/cap MEMORY.md even when oversized (>4 MiB) or invalid UTF-8.
        mem_md = root / "MEMORY.md"
        if mem_md.is_symlink():
            _quarantine_file_nolock(root, mem_md, "MEMORY.md")
            write_text_atomic(root, mem_md, "")
            quarantined_files.append("MEMORY.md")
        elif mem_md.exists() and mem_md.is_file():
            try:
                os.chmod(mem_md, 0o600)
            except OSError:
                pass
            oversized_or_lossy = False
            try:
                raw_mem = read_text_strict(root, mem_md, label="MEMORY.md")
            except DomainRefused:
                oversized_or_lossy = True
                raw_mem = _read_bounded_prefix_lossy_nolock(mem_md)
            updated_mem = scrub_fn(raw_mem)
            if updated_mem != raw_mem:
                scrubbed_files.append("MEMORY.md")
            bounded_mem, truncated_mem = _truncate_memory_md_text(updated_mem)
            if truncated_mem or oversized_or_lossy:
                capped_memory_md = True
                updated_mem = bounded_mem
            if updated_mem != raw_mem or oversized_or_lossy:
                write_text_atomic(root, mem_md, updated_mem)

        # 2. Walk every file under memory/: quarantine symlinks, non-canonical paths, oversized/corrupt files; scrub valid .md files.
        mem_dir = root / "memory"
        if mem_dir.is_dir() and not mem_dir.is_symlink():
            canonical_dirs = {mem_dir} | {
                mem_dir / sub for sub in _MUTABLE_MEMORY_SUBDIRS
            }
            non_canonical_dirs: list[Path] = []
            for dirpath, dirnames, filenames in os.walk(mem_dir, followlinks=False):
                dp = Path(dirpath)
                if dp not in canonical_dirs:
                    non_canonical_dirs.append(dp)
                kept_dirs: list[str] = []
                for dname in sorted(dirnames):
                    sub = dp / dname
                    if sub.is_symlink():
                        sub.unlink(missing_ok=True)
                    else:
                        kept_dirs.append(dname)
                dirnames[:] = kept_dirs
                for fname in sorted(filenames):
                    fpath = dp / fname
                    rel = fpath.relative_to(root).as_posix()
                    is_canonical = False
                    if (
                        not fpath.is_symlink()
                        and fpath.is_file()
                        and fname.endswith(".md")
                    ):
                        try:
                            validate_memory_relpath(rel, mode="read")
                            is_canonical = True
                        except DomainRefused:
                            is_canonical = False
                    if not is_canonical:
                        _quarantine_file_nolock(root, fpath, rel)
                        quarantined_files.append(rel)
                        continue
                    try:
                        os.chmod(fpath, 0o600)
                    except OSError:
                        pass
                    try:
                        raw_text = read_text_strict(root, fpath, label=rel)
                    except DomainRefused:
                        _quarantine_file_nolock(root, fpath, rel)
                        quarantined_files.append(rel)
                        continue
                    updated = scrub_fn(raw_text)
                    is_curated_subdir = any(
                        rel.startswith(f"memory/{sub}/")
                        for sub in _MUTABLE_MEMORY_SUBDIRS
                    )
                    if (
                        is_curated_subdir
                        and len(updated.encode("utf-8")) > MEMORY_FILE_MAX_BYTES
                    ):
                        _quarantine_file_nolock(root, fpath, rel)
                        quarantined_files.append(rel)
                        continue
                    if updated != raw_text:
                        scrubbed_files.append(rel)
                        write_text_atomic(root, fpath, updated)
            for stray_dir in reversed(non_canonical_dirs):
                try:
                    stray_dir.rmdir()
                except OSError:
                    pass

        # 2b. Enforce aggregate curated-memory quotas (MEMORY_MAX_FILES=256, MEMORY_TOTAL_MAX_BYTES=4 MiB)
        # so native writes cannot leave ordinary desk.write() or Dream staging permanently blocked.
        mutable_entries = iter_mutable_memory_files(root)
        cur_count = len(mutable_entries)
        cur_bytes = sum(int(st.st_size) for _r, _p, st in mutable_entries)
        if cur_count > MEMORY_MAX_FILES or cur_bytes > MEMORY_TOTAL_MAX_BYTES:
            existing_scoped = frozenset(read_scope_manifest(root).keys())
            candidates: list[tuple[int, int, str, Path, int]] = []
            for rel, path, st in mutable_entries:
                if rel == "MEMORY.md":
                    continue
                size = int(st.st_size)
                if pre_shift_digests is not None and rel not in pre_shift_digests:
                    tier = 0
                elif (
                    pre_shift_digests is not None
                    and rel in pre_shift_digests
                    and pre_scrub_digests.get(rel) != pre_shift_digests[rel]
                ):
                    tier = 1
                elif rel not in existing_scoped:
                    tier = 2
                else:
                    tier = 3
                candidates.append((tier, size, rel, path, size))
            # Prefer quarantining newest/lexicographically last shift-created files first, then largest shift-modified files.
            candidates.sort(key=lambda c: c[2], reverse=True)
            candidates.sort(key=lambda c: (c[0], -c[1]))
            for _tier, _sz, rel, path, size in candidates:
                if (
                    cur_count <= MEMORY_MAX_FILES
                    and cur_bytes <= MEMORY_TOTAL_MAX_BYTES
                ):
                    break
                _quarantine_file_nolock(root, path, rel)
                quarantined_files.append(rel)
                cur_count -= 1
                cur_bytes = max(0, cur_bytes - size)

        # 3. Scope ALL newly created OR modified curated memory files during members-only shifts
        # (including recovering any unfinalized active_restricted_shift guard left by a crashed shift).
        stale_guard = read_active_restricted_shift_guard(root)
        effective_scope_tk = restricted_scope_thread_key
        effective_digests = pre_shift_digests
        if (
            not effective_scope_tk
            and stale_guard is not None
            and isinstance(stale_guard.get("scope_thread_key"), str)
            and stale_guard["scope_thread_key"].strip()
        ):
            effective_scope_tk = stale_guard["scope_thread_key"].strip()
            raw_gd = stale_guard.get("pre_shift_digests")
            if isinstance(raw_gd, Mapping):
                effective_digests = {str(k): str(v) for k, v in raw_gd.items()}
        if effective_scope_tk and (
            effective_digests is not None or pre_shift_files is not None
        ):
            existing_manifest = read_scope_manifest(root)
            for rel, path, _st in iter_memory_files(root):
                if rel == "MEMORY.md" or not any(
                    rel.startswith(f"memory/{sub}/") for sub in _MUTABLE_MEMORY_SUBDIRS
                ):
                    continue
                # Never overwrite existing ownership belonging to a different members-only channel.
                existing_owner = existing_manifest.get(rel)
                if existing_owner is not None and existing_owner != effective_scope_tk:
                    continue
                is_new_or_modified = False
                if effective_digests is not None:
                    native_digest = pre_scrub_digests.get(rel)
                    if native_digest is None:
                        native_digest = _sha256_regular_file_nolock(path)
                    if (
                        rel not in effective_digests
                        or native_digest != effective_digests[rel]
                    ):
                        is_new_or_modified = True
                elif pre_shift_files is not None and rel not in pre_shift_files:
                    is_new_or_modified = True
                if is_new_or_modified:
                    record_file_scope(root, rel, effective_scope_tk)
                    newly_scoped_files.append(rel)
        # Clear active_restricted_shift guard atomically under desk_lock ONLY AFTER scope_manifest.json is updated.
        _clear_active_restricted_shift_nolock(root)

        scoped_paths = frozenset(read_scope_manifest(root).keys())
        commit_sha = git_helper.commit_desk_snapshot(
            root,
            message=shift_label,
            author_name=author_name,
            author_email=author_email,
            excluded_paths=scoped_paths,
        )

    return {
        "commit_sha": commit_sha,
        "scrubbed_files": scrubbed_files,
        "capped_memory_md": capped_memory_md,
        "newly_scoped_files": newly_scoped_files,
        "quarantined_files": quarantined_files,
        "changed": bool(
            commit_sha
            or scrubbed_files
            or capped_memory_md
            or quarantined_files
            or newly_scoped_files
        ),
    }


def collect_memory_summary(desk_root: Path) -> dict[str, Any]:
    """Collect non-sensitive aggregate memory telemetry for Board Client projections (zero filenames/content)."""
    root = desk_root.absolute()
    summary: dict[str, Any] = {
        "file_count": 0,
        "total_bytes": 0,
        "memory_md_lines": 0,
        "memory_md_bytes": 0,
        "last_episode_date": None,
        "last_dream_at_ns": None,
        "completed_shifts_since_dream": 0,
        "last_version_id": None,
        "available_version_ids": [],
        "notice": MEMORY_SUMMARY_NOTICE,
    }
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return summary

    with desk_lock(root):
        mem_files = iter_memory_files(root)
        summary["file_count"] = len(mem_files)
        summary["total_bytes"] = sum(int(st.st_size) for _rel, _p, st in mem_files)
        episode_dates: list[str] = []
        for rel, path, st in mem_files:
            if rel == "MEMORY.md":
                summary["memory_md_bytes"] = int(st.st_size)
                try:
                    raw, _fst = _read_regular_bytes_nolock(
                        path, label="MEMORY.md", max_bytes=_MAX_NON_MEMORY_READ_BYTES
                    )
                    summary["memory_md_lines"] = count_lines(
                        raw.decode("utf-8", errors="replace")
                    )
                except DomainRefused:
                    summary["memory_md_lines"] = 0
            elif (
                rel.startswith("memory/")
                and rel.count("/") == 1
                and rel.endswith(".md")
            ):
                episode_dates.append(rel[len("memory/") : -3])
        if episode_dates:
            summary["last_episode_date"] = max(episode_dates)

        dream_state_path = root / _DREAM_STATE_RELPATH
        if dream_state_path.exists() and not dream_state_path.is_symlink():
            try:
                raw, _st = _read_regular_bytes_nolock(
                    dream_state_path, label="dream_state.json", max_bytes=65_536
                )
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, Mapping):
                    last_dream = parsed.get("last_dream_at_ns")
                    if (
                        isinstance(last_dream, int)
                        and not isinstance(last_dream, bool)
                        and last_dream > 0
                    ):
                        summary["last_dream_at_ns"] = last_dream
                    shifts_since = parsed.get("completed_shifts_since_dream")
                    if (
                        isinstance(shifts_since, int)
                        and not isinstance(shifts_since, bool)
                        and shifts_since >= 0
                    ):
                        summary["completed_shifts_since_dream"] = shifts_since
                    last_ver = parsed.get("last_version_id")
                    if isinstance(last_ver, str) and last_ver.strip():
                        summary["last_version_id"] = last_ver.strip()
            except (DomainRefused, json.JSONDecodeError, UnicodeDecodeError):
                pass
        summary["available_version_ids"] = list_memory_version_ids(root, limit=5)
    return summary


_DREAM_STATE_RELPATH = ".harness/dream_state.json"


_SCOPE_MANIFEST_FILENAME = "scope_manifest.json"
_REDACTED_HISTORY_FILENAME = "redacted_history.json"
_RESTRICTED_EPISODE_STUB = (
    "## [REDACTED] restricted members-only channel episode omitted from this scope\n"
)


def split_daily_log_sections(text: str) -> list[tuple[int, int, str]]:
    """Return 1-based (start_line, end_line, section_text) tuples for a daily episodic log."""
    lines = text.splitlines(keepends=True)
    if not lines:
        return []
    sections: list[tuple[int, int, str]] = []
    start = 1
    buf: list[str] = []
    for idx, line in enumerate(lines, start=1):
        if line.startswith("## [") and buf:
            sections.append((start, idx - 1, "".join(buf)))
            start = idx
            buf = [line]
        else:
            buf.append(line)
    if buf:
        sections.append((start, len(lines), "".join(buf)))
    return sections


def is_restricted_daily_section(
    section_text: str,
    *,
    restricted_resource_refs: frozenset[str] = frozenset(),
    restricted_thread_keys: frozenset[str] = frozenset(),
    allowed_thread_key: str | None = None,
) -> bool:
    """Return True if a daily episode section belongs to a restricted members-only channel outside allowed_thread_key."""
    if allowed_thread_key:
        origin_marker = f"Origin: `{allowed_thread_key}`"
        if any(
            line.startswith("- Event: ") and origin_marker in line
            for line in section_text.splitlines()
        ):
            return False
    if "Scope: members-only" in section_text:
        return True
    if any(f"Resource: `{ref}`" in section_text for ref in restricted_resource_refs):
        return True
    if any(f"Origin: `{tk}`" in section_text for tk in restricted_thread_keys):
        return True
    return False


def redact_restricted_daily_episodes(
    text: str,
    *,
    restricted_resource_refs: frozenset[str] = frozenset(),
    restricted_thread_keys: frozenset[str] = frozenset(),
    allowed_thread_key: str | None = None,
) -> str:
    """Replace restricted members-only channel episode sections with a non-sensitive stub."""
    if not text:
        return text
    out_parts: list[str] = []
    for _start, _end, sec_text in split_daily_log_sections(text):
        if is_restricted_daily_section(
            sec_text,
            restricted_resource_refs=restricted_resource_refs,
            restricted_thread_keys=restricted_thread_keys,
            allowed_thread_key=allowed_thread_key,
        ):
            out_parts.append(_RESTRICTED_EPISODE_STUB)
        else:
            out_parts.append(sec_text)
    return "".join(out_parts)


def daily_log_line_range_is_restricted(
    text: str,
    *,
    line_start: int,
    line_end: int,
    restricted_resource_refs: frozenset[str] = frozenset(),
    restricted_thread_keys: frozenset[str] = frozenset(),
    allowed_thread_key: str | None = None,
) -> bool:
    """Return True if any daily episode section overlapping [line_start, line_end] is restricted."""
    for sec_start, sec_end, sec_text in split_daily_log_sections(text):
        if sec_end < line_start or sec_start > line_end:
            continue
        if is_restricted_daily_section(
            sec_text,
            restricted_resource_refs=restricted_resource_refs,
            restricted_thread_keys=restricted_thread_keys,
            allowed_thread_key=allowed_thread_key,
        ):
            return True
    return False


def read_scope_manifest(desk_root: Path) -> dict[str, str]:
    """Read per-Desk members-only file provenance manifest (.harness/scope_manifest.json)."""
    root = desk_root.absolute()
    manifest_path = root / ".harness" / _SCOPE_MANIFEST_FILENAME
    with desk_lock(root):
        if (
            not manifest_path.exists()
            or manifest_path.is_symlink()
            or not manifest_path.is_file()
        ):
            return {}
        try:
            raw = read_text_strict(
                root, manifest_path, label=f".harness/{_SCOPE_MANIFEST_FILENAME}"
            )
            parsed = json.loads(raw)
        except (DomainRefused, OSError, json.JSONDecodeError):
            return {}
        if not isinstance(parsed, Mapping):
            return {}
        return {
            str(k): str(v)
            for k, v in parsed.items()
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
        }


def read_redacted_history_paths(desk_root: Path) -> set[str]:
    """Read append-only history of Desk paths that were ever members-scoped (.harness/redacted_history.json)."""
    root = desk_root.absolute()
    hist_path = root / ".harness" / _REDACTED_HISTORY_FILENAME
    with desk_lock(root):
        if not hist_path.exists() or hist_path.is_symlink() or not hist_path.is_file():
            return set()
        try:
            parsed = json.loads(
                read_text_strict(
                    root, hist_path, label=f".harness/{_REDACTED_HISTORY_FILENAME}"
                )
            )
        except (DomainRefused, OSError, json.JSONDecodeError):
            return set()
        if not isinstance(parsed, list):
            return set()
        return {str(x).strip() for x in parsed if isinstance(x, str) and x.strip()}


def _record_redacted_history_nolock(root: Path, relpaths: set[str]) -> None:
    if not relpaths:
        return
    hist_path = root / ".harness" / _REDACTED_HISTORY_FILENAME
    existing = read_redacted_history_paths(root)
    merged = sorted(existing | {str(p).strip() for p in relpaths if str(p).strip()})
    if len(merged) == len(existing):
        return
    _atomic_write_bytes_nolock(
        hist_path,
        json.dumps(merged, separators=(",", ":")).encode("utf-8"),
        desk_root=root,
    )


def record_redacted_history_path(desk_root: Path, relpath: str) -> None:
    """Permanently record a Desk path in .harness/redacted_history.json so historical Git diffs exclude it even after pruning."""
    clean = str(relpath).strip()
    if not clean:
        return
    root = desk_root.absolute()
    with desk_lock(root):
        _record_redacted_history_nolock(root, {clean})


def record_file_scope(desk_root: Path, relpath: str, scope_thread_key: str) -> None:
    """Persist restricted members-only channel provenance for a Desk file under desk_lock."""
    clean_tk = validate_safe_name(scope_thread_key, "scope_thread_key")
    root = desk_root.absolute()
    manifest_path = root / ".harness" / _SCOPE_MANIFEST_FILENAME
    with desk_lock(root):
        manifest = read_scope_manifest(root)
        manifest[str(relpath)] = clean_tk
        _atomic_write_bytes_nolock(
            manifest_path,
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"),
            desk_root=root,
        )
        _record_redacted_history_nolock(root, {str(relpath)})


def remove_file_scope(desk_root: Path, relpath: str) -> None:
    """Remove a deleted Desk file from .harness/scope_manifest.json while retaining its historical redaction record."""
    root = desk_root.absolute()
    manifest_path = root / ".harness" / _SCOPE_MANIFEST_FILENAME
    with desk_lock(root):
        manifest = read_scope_manifest(root)
        if relpath not in manifest:
            return
        _record_redacted_history_nolock(root, {str(relpath)})
        manifest.pop(relpath, None)
        _atomic_write_bytes_nolock(
            manifest_path,
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"),
            desk_root=root,
        )


def remove_file_scope_prefix(desk_root: Path, prefix: str) -> None:
    """Remove all entries starting with prefix from .harness/scope_manifest.json while retaining historical redaction."""
    if not prefix:
        return
    root = desk_root.absolute()
    manifest_path = root / ".harness" / _SCOPE_MANIFEST_FILENAME
    with desk_lock(root):
        manifest = read_scope_manifest(root)
        removed = {k for k in manifest if k.startswith(prefix)}
        if not removed:
            return
        _record_redacted_history_nolock(root, removed)
        kept = {k: v for k, v in manifest.items() if not k.startswith(prefix)}
        _atomic_write_bytes_nolock(
            manifest_path,
            json.dumps(kept, sort_keys=True, separators=(",", ":")).encode("utf-8"),
            desk_root=root,
        )


def read_dream_state(desk_root: Path) -> dict[str, Any]:
    """Read per-agent Dream state JSON from .harness/dream_state.json safely."""
    root = desk_root.absolute()
    default: dict[str, Any] = {
        "last_dream_at_ns": 0,
        "completed_shifts_since_dream": 0,
        "last_version_id": None,
    }
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return default
    state_path = root / _DREAM_STATE_RELPATH
    legacy_state_path = root / ".harness" / "versions" / "dream_state.json"
    with desk_lock(root):
        chosen_path = (
            state_path
            if state_path.exists() and not state_path.is_symlink()
            else (
                legacy_state_path
                if legacy_state_path.exists() and not legacy_state_path.is_symlink()
                else None
            )
        )
        if chosen_path is None:
            return default
        try:
            raw, _st = _read_regular_bytes_nolock(
                chosen_path, label="dream_state.json", max_bytes=65_536
            )
            parsed = json.loads(raw.decode("utf-8"))
        except (DomainRefused, json.JSONDecodeError, UnicodeDecodeError):
            return default
    if not isinstance(parsed, Mapping):
        return default
    last_dream = parsed.get("last_dream_at_ns")
    shifts = parsed.get("completed_shifts_since_dream")
    last_ver = parsed.get("last_version_id")
    return {
        "last_dream_at_ns": (
            int(last_dream)
            if isinstance(last_dream, int)
            and not isinstance(last_dream, bool)
            and last_dream >= 0
            else 0
        ),
        "completed_shifts_since_dream": (
            int(shifts)
            if isinstance(shifts, int) and not isinstance(shifts, bool) and shifts >= 0
            else 0
        ),
        "last_version_id": (
            str(last_ver) if isinstance(last_ver, str) and last_ver.strip() else None
        ),
    }


def write_dream_state(desk_root: Path, state: Mapping[str, Any]) -> dict[str, Any]:
    """Persist per-agent Dream state atomically to .harness/dream_state.json (0o600)."""
    root = desk_root.absolute()
    last_dream = state.get("last_dream_at_ns", 0)
    shifts = state.get("completed_shifts_since_dream", 0)
    last_ver = state.get("last_version_id")
    normalized: dict[str, Any] = {
        "last_dream_at_ns": (
            int(last_dream)
            if isinstance(last_dream, int)
            and not isinstance(last_dream, bool)
            and last_dream >= 0
            else 0
        ),
        "completed_shifts_since_dream": (
            int(shifts)
            if isinstance(shifts, int) and not isinstance(shifts, bool) and shifts >= 0
            else 0
        ),
        "last_version_id": (
            str(last_ver).strip()
            if isinstance(last_ver, str) and last_ver.strip()
            else None
        ),
    }
    with desk_lock(root):
        harness_dir = ensure_private_dir(root / ".harness", root_boundary=root)
        state_path = harness_dir / "dream_state.json"
        write_text_atomic(
            root,
            state_path,
            json.dumps(normalized, sort_keys=True, separators=(",", ":")) + "\n",
        )
    return normalized


def increment_completed_shifts_since_dream(desk_root: Path) -> dict[str, Any]:
    """Increment completed_shifts_since_dream atomically under desk_lock."""
    root = desk_root.absolute()
    with desk_lock(root):
        current = read_dream_state(root)
        current["completed_shifts_since_dream"] = (
            int(current.get("completed_shifts_since_dream") or 0) + 1
        )
        return write_dream_state(root, current)


def enforce_session_storage_quotas_nolock(
    root: Path,
    *,
    keep_active_path: Path | None = None,
    keep_archive_path: Path | None = None,
    reserve_active_bytes: int = 0,
    reserve_archive_bytes: int = 0,
    max_active_bytes: int = SESSION_TOTAL_ACTIVE_MAX_BYTES,
    max_archive_bytes: int = SESSION_TOTAL_ARCHIVE_MAX_BYTES,
) -> int:
    """Enforce aggregate byte quotas on .harness/sessions/ and .harness/sessions/.archive/ (caller holds desk_lock)."""
    pruned = 0
    sessions_dir = root / ".harness" / "sessions"
    if (
        not sessions_dir.exists()
        or sessions_dir.is_symlink()
        or not sessions_dir.is_dir()
    ):
        return 0

    def _safe_mtime_ns(p: Path) -> int:
        try:
            return int(p.stat().st_mtime_ns)
        except OSError:
            return 0

    def _safe_size(p: Path) -> int:
        try:
            linfo = os.lstat(p)
            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
                return 0
            return int(linfo.st_size)
        except OSError:
            return 0

    # 1. Bound active session files (.harness/sessions/*.jsonl), evicting oldest shift_* first then oldest ch_*.
    keep_act = keep_active_path.absolute() if keep_active_path is not None else None
    active_entries: list[tuple[Path, int, int]] = []
    active_total = 0
    for p in sessions_dir.iterdir():
        if p.is_symlink() or not p.is_file() or not p.name.endswith(".jsonl"):
            continue
        sz = _safe_size(p)
        active_entries.append((p, _safe_mtime_ns(p), sz))
        active_total += sz
    if active_total + reserve_active_bytes > max_active_bytes:
        evictable = [
            entry
            for entry in active_entries
            if keep_act is None or entry[0].absolute() != keep_act
        ]
        # Prefer evicting ephemeral shift_* sessions before channel threads, oldest first.
        evictable.sort(
            key=lambda e: (0 if e[0].name.startswith("shift_") else 1, e[1], e[0].name)
        )
        for p, _mtime, sz in evictable:
            if active_total + reserve_active_bytes <= max_active_bytes:
                break
            try:
                p.unlink()
                active_total -= sz
                pruned += 1
            except OSError:
                continue

    # 2. Bound archived session files (.harness/sessions/.archive/*.jsonl), evicting oldest first.
    archive_dir = sessions_dir / ".archive"
    if archive_dir.exists() and not archive_dir.is_symlink() and archive_dir.is_dir():
        keep_arch = (
            keep_archive_path.absolute() if keep_archive_path is not None else None
        )
        arch_entries: list[tuple[Path, int, int]] = []
        arch_total = 0
        for p in archive_dir.iterdir():
            if p.is_symlink() or not p.is_file() or not p.name.endswith(".jsonl"):
                continue
            sz = _safe_size(p)
            arch_entries.append((p, _safe_mtime_ns(p), sz))
            arch_total += sz
        if arch_total + reserve_archive_bytes > max_archive_bytes:
            evictable_arch = [
                entry
                for entry in arch_entries
                if keep_arch is None or entry[0].absolute() != keep_arch
            ]
            evictable_arch.sort(key=lambda e: (e[1], e[0].name))
            for p, _mtime, sz in evictable_arch:
                if arch_total + reserve_archive_bytes <= max_archive_bytes:
                    break
                try:
                    p.unlink()
                    arch_total -= sz
                    pruned += 1
                except OSError:
                    continue
            # If the single kept archive itself exceeds max_archive_bytes, drop it too.
            if (
                keep_arch is not None
                and arch_total + reserve_archive_bytes > max_archive_bytes
            ):
                try:
                    if keep_arch.exists() and not keep_arch.is_symlink():
                        keep_arch.unlink()
                        pruned += 1
                except OSError:
                    pass

    return pruned


def prune_harness_artifacts(desk_root: Path, *, keep: int = 50) -> int:
    """Prune aged one-off shift transcripts, archived sessions, and offloaded tool logs.

    Preserves persistent channel sessions (``ch_*.jsonl``) and keeps the newest ``keep``
    entries in each retention bucket (one-off ``shift_*.jsonl``, ``.archive/*.jsonl``,
    and ``.harness/logs/<run_id>/``).
    """
    root = desk_root.absolute()
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return 0
    keep_n = max(1, int(keep))
    pruned = 0

    def _safe_mtime_ns(p: Path) -> int:
        try:
            return int(os.lstat(p).st_mtime_ns)
        except OSError:
            return 0

    with desk_lock(root):
        sessions_dir = root / ".harness" / "sessions"
        if (
            sessions_dir.exists()
            and not sessions_dir.is_symlink()
            and sessions_dir.is_dir()
        ):
            shift_files = [
                p
                for p in sessions_dir.iterdir()
                if not p.is_symlink()
                and p.is_file()
                and p.name.startswith("shift_")
                and p.name.endswith(".jsonl")
            ]
            shift_files.sort(key=lambda p: (_safe_mtime_ns(p), p.name), reverse=True)
            for stale in shift_files[keep_n:]:
                try:
                    stale.unlink()
                    pruned += 1
                except OSError:
                    pass

            archive_dir = sessions_dir / ".archive"
            if (
                archive_dir.exists()
                and not archive_dir.is_symlink()
                and archive_dir.is_dir()
            ):
                archived_files = [
                    p
                    for p in archive_dir.iterdir()
                    if not p.is_symlink() and p.is_file() and p.name.endswith(".jsonl")
                ]
                archived_files.sort(
                    key=lambda p: (_safe_mtime_ns(p), p.name), reverse=True
                )
                for stale in archived_files[keep_n:]:
                    try:
                        stale.unlink()
                        pruned += 1
                    except OSError:
                        pass

        logs_dir = root / ".harness" / "logs"
        if logs_dir.exists() and not logs_dir.is_symlink() and logs_dir.is_dir():
            log_runs = [
                d
                for d in logs_dir.iterdir()
                if not d.is_symlink() and d.is_dir() and not d.name.startswith(".")
            ]
            log_runs.sort(key=lambda d: (_safe_mtime_ns(d), d.name), reverse=True)
            for stale_dir in log_runs[keep_n:]:
                try:
                    shutil.rmtree(stale_dir, ignore_errors=False)
                    remove_file_scope_prefix(root, f".harness/logs/{stale_dir.name}/")
                    pruned += 1
                except OSError:
                    pass
            kept_runs = log_runs[:keep_n]
            run_stats: list[tuple[Path, int, int]] = []
            total_files = 0
            total_bytes = 0
            for d in kept_runs:
                d_files = 0
                d_bytes = 0
                try:
                    for fp in d.iterdir():
                        if fp.is_symlink() or not fp.is_file():
                            continue
                        d_files += 1
                        d_bytes += fp.stat().st_size
                except OSError:
                    continue
                run_stats.append((d, d_files, d_bytes))
                total_files += d_files
                total_bytes += d_bytes
            # Evict oldest remaining run dirs until total offloaded logs fit within Desk byte & file caps.
            for d, d_files, d_bytes in reversed(run_stats):
                if (
                    total_bytes <= HARNESS_LOG_MAX_DESK_BYTES
                    and total_files <= HARNESS_LOG_MAX_DESK_FILES
                ):
                    break
                try:
                    shutil.rmtree(d, ignore_errors=False)
                    remove_file_scope_prefix(root, f".harness/logs/{d.name}/")
                    total_files -= d_files
                    total_bytes -= d_bytes
                    pruned += 1
                except OSError:
                    pass

        _, _, ep_pruned = _prune_episode_logs_nolock(root)
        pruned += ep_pruned
        pruned += enforce_session_storage_quotas_nolock(root)
        pruned += _prune_quarantine_nolock(root)

    return pruned


__all__ = [
    "DAILY_LOG_CAP_MARKER",
    "DAILY_LOG_RE",
    "EPISODE_MAX_FILES",
    "EPISODE_TOTAL_MAX_BYTES",
    "HARNESS_LOG_MAX_DESK_BYTES",
    "HARNESS_LOG_MAX_DESK_FILES",
    "HARNESS_LOG_MAX_FILE_BYTES",
    "HARNESS_LOG_MAX_RUN_BYTES",
    "HARNESS_LOG_MAX_RUN_FILES",
    "MEMORY_FILE_MAX_BYTES",
    "MEMORY_MAX_FILES",
    "MEMORY_MD_CAP_ERROR",
    "MEMORY_MD_MAX_BYTES",
    "MEMORY_MD_MAX_LINES",
    "MEMORY_MD_TRUNCATION_MARKER",
    "MEMORY_SUMMARY_NOTICE",
    "MEMORY_TOTAL_MAX_BYTES",
    "QUARANTINE_MAX_DESK_BYTES",
    "QUARANTINE_MAX_DESK_FILES",
    "QUARANTINE_MAX_FILE_BYTES",
    "READ_MAX_LINES",
    "SAFE_NAME_RE",
    "SEARCH_MAX_LIMIT",
    "SESSION_FILE_MAX_BYTES",
    "SESSION_RECORD_MAX_BYTES",
    "SESSION_TOTAL_ACTIVE_MAX_BYTES",
    "SESSION_TOTAL_ARCHIVE_MAX_BYTES",
    "SLUG_RE",
    "append_private_file",
    "begin_restricted_shift_guard",
    "clear_active_restricted_shift_guard",
    "clear_last_rollback_receipt",
    "collect_memory_summary",
    "count_lines",
    "create_memory_snapshot_nolock",
    "daily_log_line_range_is_restricted",
    "delete_private_file",
    "derive_thread_key",
    "desk_lock",
    "enforce_session_storage_quotas_nolock",
    "ensure_private_dir",
    "file_sha256",
    "finalize_native_desk_writes",
    "increment_completed_shifts_since_dream",
    "is_restricted_daily_section",
    "iter_episode_files",
    "iter_memory_files",
    "iter_mutable_memory_files",
    "list_desk_tree",
    "list_memory_version_ids",
    "mark_restricted_shift_live",
    "pattern_subsumes",
    "prune_harness_artifacts",
    "read_active_restricted_shift_guard",
    "read_dream_state",
    "read_last_rollback_receipt",
    "read_private_file",
    "read_redacted_history_paths",
    "read_scope_manifest",
    "read_text_strict",
    "reclaim_excess_native_writes",
    "record_file_scope",
    "record_redacted_history_path",
    "recover_pending_memory_commit",
    "recover_stale_restricted_shift_guard",
    "redact_restricted_daily_episodes",
    "remove_file_scope",
    "remove_file_scope_prefix",
    "resolve_contained_path",
    "restore_memory_from_git_ref_nolock",
    "rollback_memory_snapshot",
    "scrub_secret_patterns_with_count",
    "snapshot_memory_digests",
    "snapshot_memory_relpaths",
    "split_daily_log_sections",
    "strip_invisible_control_chars",
    "unmark_restricted_shift_live",
    "validate_daily_log_filename",
    "validate_memory_relpath",
    "validate_safe_name",
    "validate_slug",
    "write_dream_state",
    "write_private_file",
    "write_text_atomic",
]
