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
import urllib.parse
import weakref
from collections.abc import Callable, Mapping
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from ..errors import AuthorizationRefused, ConflictRefused, DomainRefused

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
SAFE_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", re.ASCII)
DAILY_LOG_RE = re.compile(r"\d{4}-\d{2}-\d{2}\.md", re.ASCII)

MEMORY_MD_MAX_LINES = 200
MEMORY_MD_MAX_BYTES = 24_576
MEMORY_FILE_MAX_BYTES = 65_536
MEMORY_MAX_FILES = 256
MEMORY_TOTAL_MAX_BYTES = 4_194_304
READ_MAX_LINES = 500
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

_INVISIBLE_CONTROL_RE = re.compile(
    r"[\U000E0000-\U000E007F\u202A-\u202E\u2066-\u2069\u200E\u200F\u200B\u200C\uFEFF]+"
)
_THREAD_SLUG_CLEAN_RE = re.compile(r"[^a-zA-Z0-9._-]+")

_DESK_LOCKS_GUARD = threading.Lock()
_DESK_LOCKS: weakref.WeakValueDictionary[str, threading.RLock] = (
    weakref.WeakValueDictionary()
)

_MEMORY_SUBDIR_KINDS: Mapping[str, str] = {
    "topics": "topic",
    "tasks": "task",
    "procedures": "procedure",
}


def desk_lock(desk_root: Path) -> threading.RLock:
    """Return the process-local reentrant lock for a resolved desk_root."""
    key = str(desk_root.resolve())
    with _DESK_LOCKS_GUARD:
        lock = _DESK_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DESK_LOCKS[key] = lock
        return lock


def strip_invisible_control_chars(text: str) -> str:
    """Remove invisible Unicode Tag, BiDi override/isolate, and zero-width formatter characters."""
    if not text:
        return text
    return _INVISIBLE_CONTROL_RE.sub("", text)


def validate_safe_name(name: str, label: str = "name") -> str:
    """Validate an internal identifier against SAFE_NAME_RE (ASCII, no '..' or newlines)."""
    if (
        not isinstance(name, str)
        or "\n" in name
        or "\r" in name
        or "\x00" in name
        or SAFE_NAME_RE.fullmatch(name) is None
        or name in (".", "..")
        or ".." in name
    ):
        raise DomainRefused(f"Invalid {label}: {name!r}")
    return name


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


def _normalize_relpath_parts(relpath: str) -> tuple[str, list[str]]:
    if not isinstance(relpath, str):
        raise DomainRefused("Desk path must be a string")
    raw = relpath.strip()
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw or "\\" in raw:
        raise DomainRefused(f"Invalid Desk path: {relpath!r}")
    if raw.startswith("/") or raw.endswith("/"):
        raise DomainRefused(f"Invalid Desk path: {relpath!r}")
    parts = raw.split("/")
    for seg in parts:
        if not seg or seg in (".", ".."):
            raise DomainRefused(
                f"Path traversal or empty segment rejected: {relpath!r}"
            )
    return "/".join(parts), parts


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


def ensure_private_dir(path: Path, *, root_boundary: Path | None = None) -> Path:
    """Create and verify a non-symlink 0o700 directory (checking intermediate symlinks if bounded)."""
    target = path.absolute()
    if root_boundary is not None:
        base = root_boundary.absolute()
        try:
            rel = target.relative_to(base)
        except ValueError as exc:
            raise DomainRefused(f"Directory {target} escapes boundary {base}") from exc
        cursor = base
        cursor.mkdir(mode=0o700, parents=True, exist_ok=True)
        b_info = os.lstat(cursor)
        if stat.S_ISLNK(b_info.st_mode) or not stat.S_ISDIR(b_info.st_mode):
            raise DomainRefused(
                f"Desk boundary must be a non-symlink directory: {cursor}"
            )
        os.chmod(cursor, 0o700)
        for seg in rel.parts:
            cursor = cursor / seg
            if cursor.is_symlink():
                raise DomainRefused(f"Refused to traverse symlink directory: {cursor}")
            cursor.mkdir(mode=0o700, exist_ok=True)
            info = os.lstat(cursor)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise DomainRefused(
                    f"Desk path must be a non-symlink directory: {cursor}"
                )
            os.chmod(cursor, 0o700)
        return cursor

    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(target)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise DomainRefused(f"Desk path must be a non-symlink directory: {target}")
    os.chmod(target, 0o700)
    return target


def resolve_contained_path(desk_root: Path, relpath: str) -> Path:
    """Resolve relpath strictly within desk_root, rejecting symlinks along intermediate components."""
    root = desk_root.absolute()
    if root.exists():
        root_info = os.lstat(root)
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise DomainRefused(f"Desk root must be a non-symlink directory: {root}")
    norm, parts = _normalize_relpath_parts(relpath)
    cursor = root
    for seg in parts[:-1]:
        cursor = cursor / seg
        if cursor.is_symlink():
            raise DomainRefused(f"Refused to traverse symlink component: {norm}")
        if cursor.exists():
            c_info = os.lstat(cursor)
            if not stat.S_ISDIR(c_info.st_mode):
                raise DomainRefused(f"Expected directory component in path: {norm}")
    candidate = cursor / parts[-1]
    if candidate.is_symlink():
        raise DomainRefused(f"Refused to access symlink file: {norm}")
    resolved_root = root.resolve()
    resolved_candidate = candidate.resolve(strict=False)
    try:
        resolved_candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise DomainRefused(f"Path escapes Desk root: {norm}") from exc
    return candidate


def count_lines(text: str) -> int:
    """Return canonical line count matching Python splitlines()."""
    return len(text.splitlines())


def _read_regular_bytes_nolock(
    path: Path,
    *,
    label: str,
    max_bytes: int | None = None,
) -> tuple[bytes, os.stat_result]:
    try:
        linfo = os.lstat(path)
    except FileNotFoundError as exc:
        raise DomainRefused(f"File not found: {label}") from exc
    if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
        raise DomainRefused(f"Desk file must be a regular non-symlink file: {label}")
    if linfo.st_nlink > 1:
        raise DomainRefused(f"Desk file cannot be hard-linked: {label}")
    if max_bytes is not None and linfo.st_size > max_bytes:
        raise DomainRefused(f"Desk file exceeds {max_bytes}-byte limit: {label}")
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except FileNotFoundError as exc:
        raise DomainRefused(f"File not found: {label}") from exc
    except OSError as exc:
        raise DomainRefused(f"Refused to open Desk file {label}: {exc}") from exc
    try:
        finfo = os.fstat(fd)
        if not stat.S_ISREG(finfo.st_mode):
            raise DomainRefused(f"Desk file must be a regular file: {label}")
        if finfo.st_nlink > 1:
            raise DomainRefused(f"Desk file cannot be hard-linked: {label}")
        if max_bytes is not None and finfo.st_size > max_bytes:
            raise DomainRefused(f"Desk file exceeds {max_bytes}-byte limit: {label}")
        chunks: list[bytes] = []
        total = 0
        limit = (max_bytes + 1) if max_bytes is not None else None
        while True:
            to_read = 65_536 if limit is None else min(65_536, limit - total)
            if to_read <= 0:
                break
            chunk = os.read(fd, to_read)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise DomainRefused(
                    f"Desk file exceeds {max_bytes}-byte limit: {label}"
                )
        return b"".join(chunks), finfo
    finally:
        os.close(fd)


def _atomic_write_bytes_nolock(
    path: Path, data: bytes, *, desk_root: Path | None = None
) -> None:
    if desk_root is not None:
        ensure_private_dir(path.parent, root_boundary=desk_root)
    else:
        ensure_private_dir(path.parent)
    try:
        existing_info = os.lstat(path)
    except FileNotFoundError:
        existing_info = None
    if existing_info is not None:
        if stat.S_ISLNK(existing_info.st_mode) or not stat.S_ISREG(
            existing_info.st_mode
        ):
            raise DomainRefused(
                f"Refused to overwrite non-regular or symlink path: {path.name}"
            )
        if existing_info.st_nlink > 1:
            raise DomainRefused(f"Refused to overwrite hard-linked file: {path.name}")

    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | _O_NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("Short write to Desk temp file")
            written += n
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    else:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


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


def read_private_file(
    desk_root: Path,
    relpath: str,
    *,
    offset_line: int = 1,
    max_lines: int = 200,
) -> dict[str, Any]:
    """Read a Desk file with line-based pagination and full-file SHA-256."""
    norm, kind = validate_memory_relpath(relpath, mode="read")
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
    max_read = _MAX_NON_MEMORY_READ_BYTES
    with desk_lock(desk_root):
        target = resolve_contained_path(desk_root, norm)
        raw, _st = _read_regular_bytes_nolock(target, label=norm, max_bytes=max_read)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DomainRefused(f"Desk file is not valid UTF-8: {norm}") from exc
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


def list_desk_tree(desk_root: Path, *, prefix: str = "") -> dict[str, Any]:
    """List MEMORY.md, memory/**, skills/*/SKILL.md, and .harness/logs/** filtered by prefix."""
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

        dream_state_path = root / ".harness" / "versions" / "dream_state.json"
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
            except (DomainRefused, json.JSONDecodeError, UnicodeDecodeError):
                pass
    return summary


def _safe_thread_slug(raw: str) -> str:
    cleaned = _THREAD_SLUG_CLEAN_RE.sub("_", (raw or "").strip()).strip("._-")
    cleaned = cleaned.replace("..", "_")
    if not cleaned:
        cleaned = "default"
    return cleaned[:54]


def derive_thread_key(
    *,
    topic: str,
    resource_ref: str,
    payload: Mapping[str, Any] | None,
    run_id: str,
) -> str:
    """Derive a canonical SAFE_NAME_RE session thread_key deterministically across Zone 1 & Zone 2."""
    clean_topic = (topic or "").strip()
    clean_ref = (resource_ref or "").strip()
    if clean_topic == "message:posted" and clean_ref.startswith("channel:"):
        channel_id = clean_ref[len("channel:") :]
        return f"ch_{_safe_thread_slug(channel_id)}"
    if clean_topic == "approval:decided" and isinstance(payload, Mapping):
        event_payload = payload.get("event_payload")
        req_payload: Any = None
        if isinstance(event_payload, Mapping):
            req_payload = event_payload.get("request_payload")
        if not isinstance(req_payload, Mapping):
            req_payload = payload.get("request_payload")
        if isinstance(req_payload, Mapping):
            origin = req_payload.get("_origin_thread_key")
            if isinstance(origin, str) and origin.strip():
                try:
                    return validate_safe_name(origin.strip(), "origin_thread_key")
                except DomainRefused:
                    pass
    return f"shift_{_safe_thread_slug(run_id)}"


def pattern_subsumes(curr_pat: str, prev_pat: str) -> bool:
    """Return True if resource pattern curr_pat covers every resource matched by prev_pat."""
    curr = (curr_pat or "").strip()
    prev = (prev_pat or "").strip()
    if not curr or not prev:
        return False
    if curr == "*":
        return True
    if curr == prev:
        return True
    if curr.endswith("*"):
        return prev.startswith(curr[:-1])
    return False


_DREAM_STATE_RELPATH = ".harness/versions/dream_state.json"
_STDLIB_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I)
_STDLIB_URL_BASIC_AUTH_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")
_STDLIB_URL_RE = re.compile(r"https?://[^\s<>\"')]+")
_STDLIB_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "password",
        "access_token",
        "auth",
        "sig",
        "signature",
    }
)
_STDLIB_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_STDLIB_CREDENTIAL_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_-])AKIA[0-9A-Z]{16}"),
    re.compile(r"(?<![A-Za-z0-9_-])ASIA[0-9A-Z]{16}"),
    re.compile(r"(?<![A-Za-z0-9_-])gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{10,}"),
)


def scrub_secret_patterns_with_count(text: str) -> tuple[str, int]:
    """Pure-stdlib regex secret pattern scrubber shared across Zone 1 & Zone 2."""
    if not text:
        return text, 0
    cleaned = strip_invisible_control_chars(text)
    redacted = 0

    cleaned, n_pem = _STDLIB_PEM_PRIVATE_KEY_RE.subn("[REDACTED_PRIVATE_KEY]", cleaned)
    redacted += n_pem

    cleaned, n_bearer = _STDLIB_BEARER_RE.subn(r"\1[REDACTED]", cleaned)
    redacted += n_bearer

    cleaned, n_basic = _STDLIB_URL_BASIC_AUTH_RE.subn(r"\1[REDACTED]@", cleaned)
    redacted += n_basic

    def _replace_url(match: re.Match[str]) -> str:
        nonlocal redacted
        raw_url = match.group(0)
        trailing = ""
        while raw_url and raw_url[-1] in ".,;:!?":
            trailing = raw_url[-1] + trailing
            raw_url = raw_url[:-1]
        try:
            parsed = urllib.parse.urlsplit(raw_url)
        except ValueError:
            return match.group(0)
        if not parsed.query:
            return match.group(0)
        changed = False
        rebuilt_parts: list[str] = []
        for segment in parsed.query.split("&"):
            if "=" not in segment:
                rebuilt_parts.append(segment)
                continue
            raw_k, raw_v = segment.split("=", 1)
            decoded_k = urllib.parse.unquote_plus(raw_k).strip().lower()
            decoded_v = urllib.parse.unquote_plus(raw_v)
            if (
                decoded_k in _STDLIB_SENSITIVE_QUERY_KEYS
                and decoded_v != "[REDACTED]"
                and len(decoded_v) >= 8
            ):
                rebuilt_parts.append(f"{raw_k}=[REDACTED]")
                redacted += 1
                changed = True
            else:
                rebuilt_parts.append(segment)
        if not changed:
            return match.group(0)
        rebuilt = urllib.parse.urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                "&".join(rebuilt_parts),
                parsed.fragment,
            )
        )
        return rebuilt + trailing

    cleaned = _STDLIB_URL_RE.sub(_replace_url, cleaned)
    for pat in _STDLIB_CREDENTIAL_TOKEN_PATTERNS:
        cleaned, count = pat.subn("[REDACTED]", cleaned)
        redacted += count
    return cleaned, redacted


def read_dream_state(desk_root: Path) -> dict[str, Any]:
    """Read per-agent Dream state JSON from .harness/versions/dream_state.json safely."""
    root = desk_root.absolute()
    default: dict[str, Any] = {
        "last_dream_at_ns": 0,
        "completed_shifts_since_dream": 0,
        "last_version_id": None,
    }
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return default
    state_path = root / _DREAM_STATE_RELPATH
    with desk_lock(root):
        if not state_path.exists() or state_path.is_symlink():
            return default
        try:
            raw, _st = _read_regular_bytes_nolock(
                state_path, label="dream_state.json", max_bytes=65_536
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
    """Persist per-agent Dream state atomically to .harness/versions/dream_state.json (0o600)."""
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
        versions_dir = ensure_private_dir(
            root / ".harness" / "versions", root_boundary=root
        )
        state_path = versions_dir / "dream_state.json"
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
                    pruned += 1
                except OSError:
                    pass

    return pruned


__all__ = [
    "DAILY_LOG_CAP_MARKER",
    "DAILY_LOG_RE",
    "MEMORY_FILE_MAX_BYTES",
    "MEMORY_MAX_FILES",
    "MEMORY_MD_CAP_ERROR",
    "MEMORY_MD_MAX_BYTES",
    "MEMORY_MD_MAX_LINES",
    "MEMORY_MD_TRUNCATION_MARKER",
    "MEMORY_SUMMARY_NOTICE",
    "MEMORY_TOTAL_MAX_BYTES",
    "READ_MAX_LINES",
    "SAFE_NAME_RE",
    "SEARCH_MAX_LIMIT",
    "SLUG_RE",
    "append_private_file",
    "collect_memory_summary",
    "count_lines",
    "delete_private_file",
    "derive_thread_key",
    "desk_lock",
    "ensure_private_dir",
    "file_sha256",
    "increment_completed_shifts_since_dream",
    "iter_memory_files",
    "iter_mutable_memory_files",
    "list_desk_tree",
    "pattern_subsumes",
    "prune_harness_artifacts",
    "read_dream_state",
    "read_private_file",
    "read_text_strict",
    "resolve_contained_path",
    "scrub_secret_patterns_with_count",
    "strip_invisible_control_chars",
    "validate_daily_log_filename",
    "validate_memory_relpath",
    "validate_safe_name",
    "validate_slug",
    "write_dream_state",
    "write_private_file",
    "write_text_atomic",
]
