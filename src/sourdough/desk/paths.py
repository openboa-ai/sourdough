"""Pure Private Desk path, symlink safety, scratch cleanup, harness-file, and draft-read primitives.

Zero dependencies on ``company``, ``runtime/kernel``, ``learning``, or ``duty_run`` so lower
layers and projections can inspect Desk paths without creating circular imports.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import unicodedata
from collections.abc import Collection, Mapping
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from sqlite3 import Connection
from typing import Any
from uuid import uuid4

from ..errors import DutyRefused
from ..storage.conn import StorageRefused, has_table as _has_table, read_tx
from ..storage.db import open_reader

_NAME = re.compile(r"[a-z][a-z0-9-]{0,47}")
_AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_MAX_DRAFTS = 6
_MAX_CONTENT_BYTES = 800
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
EMPTY_DESK_DIGEST = sha256(b"[]").hexdigest()
_HOST_MANAGED_ROOTS = frozenset({"agents.md", "skills", ".desk", ".sourdough-traces"})


@dataclass(frozen=True)
class DeskLimits:
    max_drafts: int = 64
    max_content_bytes: int = 65_536
    max_total_bytes: int = 4_194_304
    max_scratch_bytes: int = 16_777_216
    max_scratch_entries: int = 512


LEGACY_DESK_LIMITS = DeskLimits(
    max_drafts=_MAX_DRAFTS,
    max_content_bytes=_MAX_CONTENT_BYTES,
    max_total_bytes=_MAX_DRAFTS * _MAX_CONTENT_BYTES * 2,
    max_scratch_bytes=16_777_216,
)
PRODUCTION_DESK_LIMITS = DeskLimits()


@dataclass(frozen=True)
class Draft:
    name: str
    revision: str
    content: str


def _validate_agent_id(agent_id: str) -> str:
    if (
        not isinstance(agent_id, str)
        or not _AGENT_ID.fullmatch(agent_id)
        or ".." in agent_id
    ):
        raise DutyRefused("Invalid Agent identity for private Desk")
    return agent_id


def desks_root(store: Path) -> Path:
    """Return the company's private desks directory sibling to the company store."""
    return store.resolve(strict=False).parent / "desks"


def desk_directory(store: Path, agent_id: str) -> Path:
    """Return the physically isolated per-Agent Desk path (/desks/<agent_id>)."""
    safe_agent = _validate_agent_id(agent_id)
    return desks_root(store) / safe_agent


def drafts_directory(store: Path, agent_id: str) -> Path:
    """Return the private drafts directory inside an Agent's Desk."""
    return desk_directory(store, agent_id) / ".desk" / "drafts"


_drafts_directory = drafts_directory


def logs_directory(store: Path, agent_id: str) -> Path:
    """Return the offloaded tool logs directory inside an Agent's Desk."""
    return desk_directory(store, agent_id) / ".desk" / "logs"


def scratch_directory(store: Path, agent_id: str, run_id: str) -> Path:
    """Return the ephemeral per-run scratch directory inside an Agent's Desk."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or ".." in run_id:
        raise DutyRefused("Invalid run_id for Desk scratch directory")
    return desk_directory(store, agent_id) / ".desk" / "scratch" / run_id


def _dir_usage(directory: Path) -> tuple[int, int]:
    """Return (total_regular_bytes, total_entry_count) without following symlinks."""
    total_bytes = 0
    total_entries = 0
    if not os.path.lexists(directory):
        return 0, 0
    for root_str, dirs, files in os.walk(directory, followlinks=False):
        root_path = Path(root_str)
        for dname in dirs:
            dpath = root_path / dname
            st = os.lstat(dpath)
            if stat.S_ISLNK(st.st_mode):
                raise DutyRefused("Symlinks are forbidden inside private Desk storage")
            total_entries += 1
        for fname in files:
            fpath = root_path / fname
            st = os.lstat(fpath)
            if stat.S_ISLNK(st.st_mode):
                raise DutyRefused("Symlinks are forbidden inside private Desk storage")
            total_entries += 1
            if stat.S_ISREG(st.st_mode):
                total_bytes += st.st_size
    return total_bytes, total_entries


def _dir_bytes(directory: Path) -> int:
    total_bytes, _entries = _dir_usage(directory)
    return total_bytes


def _safe_unlink_tree_no_follow(path: Path) -> None:
    """Remove a file, symlink, or directory tree without ever following symlinks."""
    if not os.path.lexists(path):
        return
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        os.unlink(path)
        return
    for root_str, dirs, files in os.walk(path, topdown=False, followlinks=False):
        root_path = Path(root_str)
        for fname in files:
            os.unlink(root_path / fname)
        for dname in dirs:
            dpath = root_path / dname
            dst = os.lstat(dpath)
            if stat.S_ISLNK(dst.st_mode):
                os.unlink(dpath)
            else:
                os.rmdir(dpath)
    os.rmdir(path)


def _ensure_private_dir(path: Path, stop_at: Path) -> None:
    """Create directories from stop_at down to path with mode 0o700 and refuse symlinks."""
    rel = path.relative_to(stop_at)
    current = stop_at
    for part in rel.parts:
        current = current / part
        if os.path.lexists(current):
            st = os.lstat(current)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise DutyRefused("Private Desk path must be a regular directory")
        else:
            os.mkdir(current, 0o700)
        os.chmod(current, 0o700)


def check_no_symlinks(path: Path, stop_at: Path) -> bool:
    """Verify no component between stop_at and path is a symlink; return False if absent."""
    if not os.path.lexists(path):
        return False
    rel = path.relative_to(stop_at)
    current = stop_at
    for part in rel.parts:
        current = current / part
        if not os.path.lexists(current):
            return False
        st = os.lstat(current)
        if stat.S_ISLNK(st.st_mode):
            raise DutyRefused("Symlinks are forbidden inside private Desk storage")
    return True


_check_no_symlinks = check_no_symlinks


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _active_scratch_run_ids(store: Path, agent_id: str) -> set[str]:
    if not os.path.lexists(store) or not store.is_file():
        return set()
    active: set[str] = set()
    try:
        conn = open_reader(store)
    except StorageRefused:
        # Uninitialized/non-v1 placeholder path (e.g. pre-founding scratch test);
        # real SQLite errors on an open company store must never collapse to empty set.
        return set()
    with closing(conn) as db, read_tx(db):
        if _has_table(db, "work_runs"):
            for (rid,) in db.execute(
                "SELECT run_id FROM work_runs WHERE agent_id = ? AND status = 'running'",
                (agent_id,),
            ).fetchall():
                if isinstance(rid, str) and rid:
                    active.add(rid)
    return active


def allocate_run_scratch(
    store: Path,
    agent_id: str,
    run_id: str,
    *,
    limits: DeskLimits = PRODUCTION_DESK_LIMITS,
    active_run_ids: Collection[str] | None = None,
) -> Path:
    """Create an isolated ephemeral scratch directory for one run under .desk/scratch/<run_id>/."""
    root = store.resolve(strict=False).parent
    scratch_root = desk_directory(store, agent_id) / ".desk" / "scratch"
    target = scratch_directory(store, agent_id, run_id)
    _ensure_private_dir(scratch_root, root)
    keep_runs = (
        set(active_run_ids)
        if active_run_ids is not None
        else _active_scratch_run_ids(store, agent_id)
    )
    keep_runs.add(run_id)
    for entry in sorted(scratch_root.iterdir(), key=lambda p: p.name):
        if entry.name not in keep_runs:
            _safe_unlink_tree_no_follow(entry)
    _ensure_private_dir(target, root)
    used_bytes, used_entries = _dir_usage(scratch_root)
    if used_bytes > limits.max_scratch_bytes:
        raise DutyRefused("Private Desk scratch byte quota exceeded")
    if used_entries > limits.max_scratch_entries:
        raise DutyRefused("Private Desk scratch entry quota exceeded")
    return target


def cleanup_run_scratch(store: Path, agent_id: str, run_id: str) -> None:
    """Remove an ephemeral per-run scratch directory safely without following symlinks."""
    root = store.resolve(strict=False).parent
    target = scratch_directory(store, agent_id, run_id)
    if not os.path.lexists(target):
        return
    if os.path.lexists(target.parent) and not check_no_symlinks(target.parent, root):
        return
    _safe_unlink_tree_no_follow(target)


def compute_agent_desk_digest(store: Path, agent_id: str) -> str:
    """Compute canonical SHA-256 over sorted (filename, file_sha256) of .desk/drafts/*.json."""
    root = store.resolve(strict=False).parent
    drafts_dir = drafts_directory(store, agent_id)
    if not check_no_symlinks(drafts_dir, root):
        return EMPTY_DESK_DIGEST
    st = os.lstat(drafts_dir)
    if not stat.S_ISDIR(st.st_mode):
        raise DutyRefused("Private Desk drafts path must be a regular directory")
    entries: list[tuple[str, str]] = []
    for entry in sorted(drafts_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.suffix != ".json":
            continue
        est = os.lstat(entry)
        if stat.S_ISLNK(est.st_mode) or not stat.S_ISREG(est.st_mode):
            raise DutyRefused("Private Desk draft must be a regular file")
        if est.st_nlink != 1:
            raise DutyRefused("Hard-link aliases are forbidden inside private Desk")
        fd = os.open(entry, os.O_RDONLY | _O_NOFOLLOW)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                raise DutyRefused("Private Desk draft file failed inode validation")
            chunks: list[bytes] = []
            while chunk := os.read(fd, 65_536):
                chunks.append(chunk)
        finally:
            os.close(fd)
        entries.append((entry.name, sha256(b"".join(chunks)).hexdigest()))
    entries.sort()
    return sha256(
        json.dumps(entries, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def assert_writable_desk_relative_path(relative_path: str) -> PurePosixPath:
    """Reject writes targeting host-managed Desk roots (AGENTS.md, skills/, .desk/, .sourdough-traces/)."""
    if (
        not isinstance(relative_path, str)
        or not relative_path
        or "\\" in relative_path
        or "\x00" in relative_path
        or relative_path.startswith("/")
    ):
        raise DutyRefused("Invalid Desk relative path")
    posix = PurePosixPath(relative_path)
    if not posix.parts or any(part in ("", ".", "..") for part in posix.parts):
        raise DutyRefused("Invalid Desk relative path")
    top = posix.parts[0]
    if (
        unicodedata.normalize("NFC", top).casefold() in _HOST_MANAGED_ROOTS
        or unicodedata.normalize("NFKC", top).casefold() in _HOST_MANAGED_ROOTS
    ):
        raise DutyRefused(
            "Host-managed Desk harness files (AGENTS.md, skills/, .desk/, .sourdough-traces/) are read-only"
        )
    return posix


def _remove_path_no_symlinks(path: Path, stop_at: Path) -> None:
    if not os.path.lexists(path):
        return
    if not check_no_symlinks(path, stop_at):
        return
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode):
        for root_str, dirs, files in os.walk(path, topdown=False, followlinks=False):
            root_path = Path(root_str)
            for name in (*files, *dirs):
                child = root_path / name
                cst = os.lstat(child)
                if stat.S_ISLNK(cst.st_mode):
                    raise DutyRefused(
                        "Symlinks are forbidden inside private Desk storage"
                    )
        shutil.rmtree(path, ignore_errors=False)
    else:
        path.unlink()


def _write_file_atomic(directory: Path, filename: str, data: bytes) -> None:
    tmp_path = directory / f".tmp-{uuid4().hex}-{filename}"
    fd = os.open(
        tmp_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
        0o600,
    )
    try:
        os.write(fd, data)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    os.close(fd)
    target = directory / filename
    if os.path.lexists(target) and stat.S_ISLNK(os.lstat(target).st_mode):
        tmp_path.unlink()
        raise DutyRefused("Symlinks are forbidden inside private Desk storage")
    os.replace(tmp_path, target)
    os.chmod(target, 0o600)
    _fsync_dir(directory)


def write_desk_harness_files(
    store: Path,
    agent_id: str,
    *,
    agents_md: str,
    skills: Mapping[str, Mapping[str, bytes]],
) -> Path:
    """Atomically materialize read-only AGENTS.md and skills/<name>/SKILL.md inside an Agent Desk."""
    if not isinstance(agents_md, str):
        raise DutyRefused("AGENTS.md content must be a string")
    root = store.resolve(strict=False).parent
    desk = desk_directory(store, agent_id)
    _ensure_private_dir(desk, root)
    _ensure_private_dir(desk / ".desk", root)
    _write_file_atomic(desk, "AGENTS.md", agents_md.encode("utf-8"))

    skills_root = desk / "skills"
    _ensure_private_dir(skills_root, root)
    seen_folded_skills: dict[str, str] = {}
    for skill_name in sorted(skills.keys()):
        folded = unicodedata.normalize("NFC", str(skill_name)).casefold()
        if folded in seen_folded_skills:
            raise DutyRefused(
                f"Skill directory names collide case-insensitively: {seen_folded_skills[folded]!r} vs {skill_name!r}"
            )
        seen_folded_skills[folded] = str(skill_name)
    expected_skills = set(skills.keys())
    for entry in sorted(skills_root.iterdir(), key=lambda p: p.name):
        est = os.lstat(entry)
        if stat.S_ISLNK(est.st_mode):
            raise DutyRefused("Symlinks are forbidden inside private Desk storage")
        if entry.name not in expected_skills:
            _remove_path_no_symlinks(entry, root)

    for skill_name, rel_files in sorted(skills.items()):
        if (
            not isinstance(skill_name, str)
            or not _AGENT_ID.fullmatch(skill_name)
            or ".." in skill_name
            or skill_name.startswith(".")
        ):
            raise DutyRefused(f"Invalid skill directory name: {skill_name!r}")
        skill_dir = skills_root / skill_name
        _ensure_private_dir(skill_dir, root)

        expected_rel_paths: set[str] = set()
        for raw_rel, content_bytes in sorted(rel_files.items()):
            posix = PurePosixPath(raw_rel)
            if (
                posix.is_absolute()
                or not posix.parts
                or any(p in ("", ".", "..") or p.startswith(".") for p in posix.parts)
            ):
                raise DutyRefused(f"Invalid projected skill file path: {raw_rel!r}")
            expected_rel_paths.add(posix.as_posix())
            target_parent = skill_dir.joinpath(*posix.parts[:-1])
            _ensure_private_dir(target_parent, root)
            _write_file_atomic(target_parent, posix.parts[-1], bytes(content_bytes))

        for root_str, dirs, files in os.walk(
            skill_dir, topdown=False, followlinks=False
        ):
            cur_path = Path(root_str)
            for fname in files:
                fpath = cur_path / fname
                fst = os.lstat(fpath)
                if stat.S_ISLNK(fst.st_mode):
                    raise DutyRefused(
                        "Symlinks are forbidden inside private Desk storage"
                    )
                rel_posix = fpath.relative_to(skill_dir).as_posix()
                if rel_posix not in expected_rel_paths:
                    fpath.unlink()
            for dname in dirs:
                dpath = cur_path / dname
                dst = os.lstat(dpath)
                if stat.S_ISLNK(dst.st_mode):
                    raise DutyRefused(
                        "Symlinks are forbidden inside private Desk storage"
                    )
                if not any(dpath.iterdir()):
                    dpath.rmdir()
    _fsync_dir(skills_root)
    _fsync_dir(desk)
    return desk


def _read_draft_file(
    path: Path, *, limits: DeskLimits = LEGACY_DESK_LIMITS
) -> Draft | None:
    if not os.path.lexists(path):
        return None
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise DutyRefused("Private Desk draft must be a regular file")
    if st.st_nlink != 1:
        raise DutyRefused("Hard-link aliases are forbidden inside private Desk")
    fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    try:
        max_read = limits.max_content_bytes * 8 + 4096
        raw = os.read(fd, max_read + 1)
    finally:
        os.close(fd)
    if len(raw) > max_read:
        raise DutyRefused("Private Desk snapshot exceeds its admitted bounds")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise DutyRefused("Private Desk draft file is corrupted") from error
    if not isinstance(payload, dict) or set(payload) != {
        "name",
        "revision",
        "content",
    }:
        raise DutyRefused("Private Desk draft file has invalid metadata")
    name = payload["name"]
    revision = payload["revision"]
    content = payload["content"]
    if (
        not isinstance(name, str)
        or not isinstance(revision, str)
        or not isinstance(content, str)
        or not _NAME.fullmatch(name)
        or len(content.encode("utf-8")) > limits.max_content_bytes
    ):
        raise DutyRefused("Private Desk snapshot exceeds its admitted bounds")
    return Draft(name=name, revision=revision, content=content)


def ensure_private_desk(
    database: Connection, company_id: str, agent_id: str, execution_profile: str
) -> None:
    revision = sha256(
        f"{company_id}:{agent_id}:{execution_profile}".encode()
    ).hexdigest()
    database.execute(
        "INSERT INTO private_desk VALUES (?,?) ON CONFLICT(agent_id) DO NOTHING",
        (agent_id, revision),
    )


def draft_at_revision(
    store: Path,
    agent_id: str,
    name: str,
    revision: str,
    *,
    limits: DeskLimits = PRODUCTION_DESK_LIMITS,
) -> Draft | None:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return None
    root = store.resolve(strict=False).parent
    drafts_dir = drafts_directory(store, agent_id)
    if not check_no_symlinks(drafts_dir, root):
        return None
    draft_path = drafts_dir / f"{name}.json"
    if not os.path.lexists(draft_path):
        return None
    draft = _read_draft_file(draft_path, limits=limits)
    if draft is None or draft.revision != revision or draft.name != name:
        return None
    return draft


DEFAULT_OFFLOAD_READ_BYTES = 2048
MAX_OFFLOAD_READ_BYTES = 16_384
_DEFAULT_OFFLOAD_READ_BYTES = DEFAULT_OFFLOAD_READ_BYTES
_MAX_OFFLOAD_READ_BYTES = MAX_OFFLOAD_READ_BYTES


def _check_regular_no_symlink(path: Path, stop_at: Path) -> None:
    if not os.path.lexists(path):
        raise DutyRefused("Requested log file does not exist")
    rel = path.relative_to(stop_at)
    current = stop_at
    for part in rel.parts:
        current = current / part
        if not os.path.lexists(current):
            raise DutyRefused("Requested log file does not exist")
        st = os.lstat(current)
        if stat.S_ISLNK(st.st_mode):
            raise DutyRefused("Symlinks are forbidden inside private Desk storage")


def read_offloaded_log_slice(
    store: Path,
    agent_id: str,
    log_path: str,
    *,
    offset: int = 0,
    limit: int = _DEFAULT_OFFLOAD_READ_BYTES,
) -> dict[str, Any]:
    """Read a bounded byte slice from <desk>/.desk/logs/<file> with symlink/inode checks."""
    from pathlib import PurePosixPath

    if "\\" in log_path or "\x00" in log_path or log_path.startswith("/"):
        raise DutyRefused("Invalid offloaded log path")
    posix = PurePosixPath(log_path)
    if (
        len(posix.parts) != 3
        or posix.parts[0] != ".desk"
        or posix.parts[1] != "logs"
        or posix.parts[2] in ("", ".", "..")
        or posix.parts[2].startswith(".")
    ):
        raise DutyRefused("Offloaded log path must target .desk/logs/<file>")
    if type(offset) is not int or offset < 0:
        raise DutyRefused("offset must be a nonnegative integer")
    if type(limit) is not int or limit < 1:
        raise DutyRefused("limit must be a positive integer")
    bounded_limit = min(limit, _MAX_OFFLOAD_READ_BYTES)

    root = store.resolve(strict=False).parent
    target = desk_directory(store, agent_id) / ".desk" / "logs" / posix.parts[2]
    _check_regular_no_symlink(target, root)
    st = os.lstat(target)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise DutyRefused("Offloaded log target must be a regular file")
    fd = os.open(target, os.O_RDONLY | _O_NOFOLLOW)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            raise DutyRefused("Offloaded log target failed regular-file validation")
        total_bytes = int(fst.st_size)
        if offset >= total_bytes:
            raw_chunk = b""
        else:
            os.lseek(fd, offset, os.SEEK_SET)
            raw_chunk = os.read(fd, bounded_limit)
    finally:
        os.close(fd)
    return {
        "ok": True,
        "log_path": log_path,
        "offset": offset,
        "total_bytes": total_bytes,
        "content": raw_chunk.decode("utf-8", errors="replace"),
        "eof": offset + len(raw_chunk) >= total_bytes,
    }


__all__ = [
    "DEFAULT_OFFLOAD_READ_BYTES",
    "EMPTY_DESK_DIGEST",
    "LEGACY_DESK_LIMITS",
    "MAX_OFFLOAD_READ_BYTES",
    "PRODUCTION_DESK_LIMITS",
    "DeskLimits",
    "Draft",
    "_AGENT_ID",
    "_DEFAULT_OFFLOAD_READ_BYTES",
    "_HOST_MANAGED_ROOTS",
    "_MAX_CONTENT_BYTES",
    "_MAX_DRAFTS",
    "_MAX_OFFLOAD_READ_BYTES",
    "_NAME",
    "_O_NOFOLLOW",
    "_RUN_ID",
    "_check_no_symlinks",
    "_dir_bytes",
    "_dir_usage",
    "_drafts_directory",
    "_ensure_private_dir",
    "_fsync_dir",
    "_read_draft_file",
    "_remove_path_no_symlinks",
    "_safe_unlink_tree_no_follow",
    "_validate_agent_id",
    "_write_file_atomic",
    "_active_scratch_run_ids",
    "allocate_run_scratch",
    "assert_writable_desk_relative_path",
    "check_no_symlinks",
    "cleanup_run_scratch",
    "compute_agent_desk_digest",
    "desk_directory",
    "desks_root",
    "draft_at_revision",
    "drafts_directory",
    "ensure_private_desk",
    "logs_directory",
    "read_offloaded_log_slice",
    "scratch_directory",
    "write_desk_harness_files",
]
