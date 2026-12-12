"""CBSE-hardened sandbox workspace filesystem sync, diff capture, export, and stream draining."""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import re
import shutil
import signal
import stat
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Final, NoReturn

from sourdough.foundation.errors import (
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ports import (
    ExportedFile,
    FileChange,
    SandboxSpec,
    WorkspaceDiff,
)
from sourdough.foundation.types import CancellationToken, sha256_hex

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

DEFAULT_IGNORE_PATTERNS: tuple[str, ...] = (
    ".git",
    ".git/**",
    "__pycache__",
    "__pycache__/**",
    ".pytest_cache",
    ".pytest_cache/**",
    ".mypy_cache",
    ".mypy_cache/**",
    ".ruff_cache",
    ".ruff_cache/**",
    ".DS_Store",
)


def compute_profile_billing_factor(spec: SandboxSpec) -> Decimal:
    """Pure deterministic `>= 1` billing multiplier derived from vCPU and memory allocation."""
    vcpu_factor = Decimal(max(1, spec.max_vcpu)) / Decimal(2)
    mem_gib = Decimal(max(1, spec.max_memory_bytes)) / Decimal(1024 * 1024 * 1024)
    mem_factor = mem_gib / Decimal(2)
    return max(Decimal(1), vcpu_factor, mem_factor).quantize(Decimal("0.01"))


@dataclass(frozen=True, slots=True)
class _IgnoreRule:
    """Single parsed `.gitignore`-style rule scoped to `base_dir`."""

    base_dir: str
    regex: re.Pattern[str]
    negated: bool
    dir_only: bool
    anchored: bool


def _strip_unescaped_trailing_spaces(line: str) -> str:
    """Strip unescaped trailing ASCII spaces per Git `.gitignore` semantics."""
    end = len(line)
    while end > 0 and line[end - 1] == " ":
        bs = 0
        pos = end - 2
        while pos >= 0 and line[pos] == "\\":
            bs += 1
            pos -= 1
        if bs % 2 == 1:
            break
        end -= 1
    return line[:end]


_POSIX_CHAR_CLASSES: Final[dict[str, str]] = {
    "alnum": "0-9A-Za-z",
    "alpha": "A-Za-z",
    "ascii": r"\x00-\x7f",
    "blank": " \t",
    "cntrl": r"\x00-\x1f\x7f",
    "digit": "0-9",
    "graph": r"\x21-\x7e",
    "lower": "a-z",
    "print": r"\x20-\x7e",
    "punct": r"!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~",
    "space": r" \t\n\r\f\v",
    "upper": "A-Z",
    "word": "0-9A-Za-z_",
    "xdigit": "0-9A-Fa-f",
}


def _match_posix_char_class(pattern: str, pos: int) -> tuple[str, int] | None:
    """Match a POSIX character class `[:name:]` at `pos`, returning `(regex_chars, next_pos)`."""
    if not pattern.startswith("[:", pos):
        return None
    close = pattern.find(":]", pos + 2)
    if close == -1:
        return None
    chars = _POSIX_CHAR_CLASSES.get(pattern[pos + 2 : close])
    if chars is None:
        return None
    return chars, close + 2


def _compile_bracket_class(pattern: str, idx: int) -> tuple[str, int]:
    """Compile one Git bracket class `[...]` honoring leading `]`, POSIX classes, and escapes."""
    length = len(pattern)
    cls_start = idx + 1
    neg = cls_start < length and pattern[cls_start] in {"!", "^"}
    pos = cls_start + (1 if neg else 0)
    chars: list[str] = []
    first = True
    while pos < length:
        ch = pattern[pos]
        if ch == "]" and not first:
            prefix = "^" if neg else ""
            return f"[{prefix}{''.join(chars)}]", pos + 1
        posix = _match_posix_char_class(pattern, pos)
        if posix is not None:
            chars.append(posix[0])
            pos = posix[1]
        elif ch == "\\" and pos + 1 < length:
            nxt = pattern[pos + 1]
            chars.append(f"\\{nxt}" if nxt in {"\\", "-", "[", "]", "^"} else nxt)
            pos += 2
        else:
            chars.append(f"\\{ch}" if ch in {"\\", "[", "]"} else ch)
            pos += 1
        first = False
    return re.escape("["), idx + 1


def _glob_to_git_regex(pattern: str) -> re.Pattern[str]:
    """Compile Git-compatible path glob honoring backslash escapes, `**`, `*`, `?`, `[...]`."""
    out: list[str] = ["^"]
    idx = 0
    length = len(pattern)
    while idx < length:
        at_seg_start = idx == 0 or pattern[idx - 1] == "/"
        if pattern[idx] == "\\":
            if idx + 1 < length:
                out.append(re.escape(pattern[idx + 1]))
                idx += 2
            else:
                idx += 1
        elif at_seg_start and pattern.startswith("**/", idx):
            out.append("(?:.+/)?")
            idx += 3
        elif pattern.startswith("/**", idx) and idx + 3 == length:
            out.append("/.+")
            idx += 3
        elif at_seg_start and pattern.startswith("**", idx) and idx + 2 == length:
            out.append(".*")
            idx += 2
        elif pattern[idx] == "*":
            out.append("[^/]*")
            idx += 1
        elif pattern[idx] == "?":
            out.append("[^/]")
            idx += 1
        elif pattern[idx] == "[":
            cls_rx, idx = _compile_bracket_class(pattern, idx)
            out.append(cls_rx)
        else:
            out.append(re.escape(pattern[idx]))
            idx += 1
    out.append(r"\Z")
    return re.compile("".join(out))


def _parse_ignore_rules(patterns: Sequence[str], *, base_dir: str = "") -> list[_IgnoreRule]:
    """Parse ordered `.gitignore` rules supporting escapes, `dir/`, `/root`, `**`, `!negation`."""
    rules: list[_IgnoreRule] = []
    for raw in patterns:
        line = _strip_unescaped_trailing_spaces(raw.rstrip("\r\n"))
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        body = line[1:] if negated else line
        if not body:
            continue
        dir_only = body.endswith("/")
        if dir_only:
            body = body.rstrip("/")
        if not body:
            continue
        anchored = body.startswith("/") or ("/" in body)
        body = body.lstrip("/")
        if not body:
            continue
        rules.append(
            _IgnoreRule(
                base_dir=base_dir,
                regex=_glob_to_git_regex(body),
                negated=negated,
                dir_only=dir_only,
                anchored=anchored,
            )
        )
    return rules


def _rule_matches_path(rule: _IgnoreRule, rel_path: str, *, is_dir: bool) -> bool:
    """Check whether one `.gitignore` rule matches `rel_path`."""
    if rule.dir_only and not is_dir:
        return False
    if rule.base_dir:
        prefix = f"{rule.base_dir}/"
        if not rel_path.startswith(prefix):
            return False
        scoped = rel_path[len(prefix) :]
    else:
        scoped = rel_path
    if rule.anchored:
        return rule.regex.match(scoped) is not None
    base_name = scoped.rsplit("/", 1)[-1]
    return rule.regex.match(base_name) is not None or rule.regex.match(scoped) is not None


def _matches_ignore_rules(rel_path: str, rules: Sequence[_IgnoreRule], *, is_dir: bool) -> bool:
    """Evaluate ordered `.gitignore` rules (last matching rule wins, supporting `!negation`)."""
    ignored = False
    for rule in rules:
        if _rule_matches_path(rule, rel_path, is_dir=is_dir):
            ignored = not rule.negated
    return ignored


def _is_path_or_ancestor_ignored(
    rel_path: str,
    rules: Sequence[_IgnoreRule],
    *,
    is_dir: bool,
) -> bool:
    """Return True if any parent directory or `rel_path` itself is ignored under `rules`."""
    parts = rel_path.split("/")
    for idx in range(1, len(parts)):
        ancestor = "/".join(parts[:idx])
        if _matches_ignore_rules(ancestor, rules, is_dir=True):
            return True
    return _matches_ignore_rules(rel_path, rules, is_dir=is_dir)


def _load_gitignore_rules(dir_path: pathlib.Path, *, rel_dir: str) -> list[_IgnoreRule]:
    """Read and parse a regular `.gitignore` inside `dir_path`, failing closed on errors/caps."""
    gitignore = dir_path / ".gitignore"
    try:
        lst = gitignore.lstat()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ServiceUnavailableError(
            "sandbox_gitignore_unreadable",
            f".gitignore at '{rel_dir or '.'}' could not be accessed: {exc}",
        ) from exc
    if stat.S_ISDIR(lst.st_mode):
        return []
    if not stat.S_ISREG(lst.st_mode):
        raise ServiceUnavailableError(
            "sandbox_gitignore_unreadable",
            f".gitignore at '{rel_dir or '.'}' is not a regular file.",
        )
    try:
        gi_raw = _read_regular_nofollow(gitignore, max_bytes=_MAX_GITIGNORE_BYTES)
    except PayloadTooLargeError as exc:
        raise PayloadTooLargeError(
            "sandbox_gitignore_too_large",
            f".gitignore at '{rel_dir or '.'}' exceeds {_MAX_GITIGNORE_BYTES} bytes.",
        ) from exc
    except OSError as exc:
        raise ServiceUnavailableError(
            "sandbox_gitignore_unreadable",
            f".gitignore at '{rel_dir or '.'}' could not be read: {exc}",
        ) from exc
    if gi_raw is None:
        raise ServiceUnavailableError(
            "sandbox_gitignore_unreadable",
            f".gitignore at '{rel_dir or '.'}' could not be safely read.",
        )
    gi_lines = gi_raw.decode("utf-8", errors="ignore").splitlines()
    if len(gi_lines) > _MAX_GITIGNORE_PATTERNS:
        raise PayloadTooLargeError(
            "sandbox_gitignore_too_many_lines",
            f".gitignore at '{rel_dir or '.'}' exceeds {_MAX_GITIGNORE_PATTERNS} lines.",
        )
    return _parse_ignore_rules(gi_lines, base_dir=rel_dir)


def _abort_walk_error(err: OSError) -> NoReturn:
    """Fail diff capture immediately on walk errors instead of emitting false deletions."""
    raise ServiceUnavailableError(
        "sandbox_walk_failed",
        f"Sandbox workspace enumeration failed: {err}",
    ) from err


def _active_rules_for_dir(
    base_rules: Sequence[_IgnoreRule],
    nested_rules_by_dir: Mapping[str, list[_IgnoreRule]],
    rel_dir: str,
) -> list[_IgnoreRule]:
    """Assemble ordered ignore rules active at `rel_dir` from root down to `rel_dir`."""
    active = list(base_rules)
    if "" in nested_rules_by_dir:
        active.extend(nested_rules_by_dir[""])
    if rel_dir:
        parts = rel_dir.split("/")
        for idx in range(1, len(parts) + 1):
            anc = "/".join(parts[:idx])
            if anc in nested_rules_by_dir:
                active.extend(nested_rules_by_dir[anc])
    return active


def _is_cbse_forbidden_path(rel_path: str) -> bool:
    low = rel_path.lower()
    return low in {".git", ".gitattributes", ".gitmodules"} or low.startswith(".git/")


def _read_regular_nofollow(path: pathlib.Path, *, max_bytes: int | None = None) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            return None
        if max_bytes is not None and st.st_size > max_bytes:
            raise PayloadTooLargeError(
                "export_file_too_large",
                f"Export file '{path.name}' exceeds {max_bytes} bytes.",
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            total += len(buf)
            if max_bytes is not None and total > max_bytes:
                raise PayloadTooLargeError(
                    "export_file_too_large",
                    f"Export file '{path.name}' exceeds {max_bytes} bytes.",
                )
            chunks.append(buf)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _has_utf16_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _is_invalid_workspace_entry(rel: str) -> bool:
    """Reject surrogate, NUL, backslash, traversal, and CBSE-forbidden workspace paths."""
    if (
        not rel
        or _has_utf16_surrogate(rel)
        or "\\" in rel
        or "\x00" in rel
        or _is_cbse_forbidden_path(rel)
    ):
        return True
    return any(part in {"", ".", ".."} for part in rel.split("/"))


def _scan_dir_files(
    *,
    current_root: str,
    file_names: Sequence[str],
    rel_dir: str,
    rules: Sequence[_IgnoreRule],
    resolved_root: pathlib.Path,
    baseline_files: Mapping[str, str],
    baseline_modes: Mapping[str, int] | None,
    max_file_bytes: int,
    max_commit_diff_bytes: int,
    max_diff_entries: int,
    seen: set[str],
    changes: list[FileChange],
    rejected: list[str],
    skipped_dir_prefixes: list[str],
    total_bytes: int,
) -> int:
    for fname in sorted(file_names):
        rel = f"{rel_dir}/{fname}" if rel_dir else fname
        if _is_invalid_workspace_entry(rel):
            rejected.append(rel)
            skipped_dir_prefixes.append(f"{rel}/")
            continue
        if _matches_ignore_rules(rel, rules, is_dir=False):
            continue
        full = pathlib.Path(current_root) / fname
        outcome = _inspect_candidate_file(
            full,
            rel=rel,
            resolved_root=resolved_root,
            baseline_files=baseline_files,
            baseline_modes=baseline_modes,
            max_file_bytes=max_file_bytes,
        )
        if outcome == "rejected":
            rejected.append(rel)
            skipped_dir_prefixes.append(f"{rel}/")
            continue
        if outcome == "skipped_symlink":
            seen.add(rel)
            skipped_dir_prefixes.append(f"{rel}/")
            continue
        seen.add(rel)
        if isinstance(outcome, FileChange):
            if len(changes) >= max_diff_entries:
                raise PayloadTooLargeError(
                    "sandbox_diff_too_many_entries",
                    f"Captured sandbox diff exceeds {max_diff_entries} file entries.",
                )
            if outcome.content is not None:
                total_bytes += len(outcome.content)
                if total_bytes > max_commit_diff_bytes:
                    raise PayloadTooLargeError(
                        "sandbox_diff_too_large",
                        f"Captured sandbox diff exceeds {max_commit_diff_bytes} bytes.",
                    )
            changes.append(outcome)
    return total_bytes


_MAX_GITIGNORE_BYTES = 64 * 1024
_MAX_GITIGNORE_PATTERNS = 1024


def capture_workspace_diff_from_dir(
    workspace_dir: pathlib.Path,
    baseline_files: Mapping[str, str],
    *,
    baseline_modes: Mapping[str, int] | None = None,
    ignore_patterns: Sequence[str] = (),
    max_file_bytes: int = 16 * 1024 * 1024,
    max_commit_diff_bytes: int = 32 * 1024 * 1024,
    max_diff_entries: int = 2048,
    max_scan_entries: int = 10_000,
) -> WorkspaceDiff:
    """Walk `workspace_dir` enforcing CBSE, hardlink, symlink, `.gitignore`, count, & byte caps."""
    if not workspace_dir.is_dir():
        raise ServiceUnavailableError(
            "sandbox_workspace_unavailable",
            f"Sandbox workspace directory is unavailable: {workspace_dir}",
        )
    base_rules = _parse_ignore_rules(list(DEFAULT_IGNORE_PATTERNS) + list(ignore_patterns))
    nested_rules_by_dir: dict[str, list[_IgnoreRule]] = {}
    all_rules: list[_IgnoreRule] = list(base_rules)

    resolved_root = workspace_dir.resolve()
    seen: set[str] = set()
    changes: list[FileChange] = []
    rejected: list[str] = []
    skipped_dir_prefixes: list[str] = []
    total_bytes = 0
    scanned_entries = 0

    for current_root, dir_names, file_names in os.walk(
        workspace_dir, followlinks=False, onerror=_abort_walk_error
    ):
        scanned_entries += len(dir_names) + len(file_names)
        if scanned_entries > max_scan_entries:
            raise PayloadTooLargeError(
                "sandbox_file_count_exceeded",
                f"Sandbox workspace exceeds maximum scanned entry cap ({max_scan_entries}).",
            )
        rel_dir = pathlib.Path(current_root).relative_to(workspace_dir).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        local_rules = _load_gitignore_rules(pathlib.Path(current_root), rel_dir=rel_dir)
        if local_rules:
            nested_rules_by_dir[rel_dir] = local_rules
            all_rules.extend(local_rules)

        active_rules = _active_rules_for_dir(base_rules, nested_rules_by_dir, rel_dir)

        _prune_ignored_dirs(
            dir_names,
            rel_dir,
            active_rules,
            seen,
            rejected,
            skipped_dir_prefixes,
            current_root=pathlib.Path(current_root),
            resolved_root=resolved_root,
        )
        total_bytes = _scan_dir_files(
            current_root=current_root,
            file_names=file_names,
            rel_dir=rel_dir,
            rules=active_rules,
            resolved_root=resolved_root,
            baseline_files=baseline_files,
            baseline_modes=baseline_modes,
            max_file_bytes=max_file_bytes,
            max_commit_diff_bytes=max_commit_diff_bytes,
            max_diff_entries=max_diff_entries,
            seen=seen,
            changes=changes,
            rejected=rejected,
            skipped_dir_prefixes=skipped_dir_prefixes,
            total_bytes=total_bytes,
        )

    rejected_set = set(rejected)
    skipped_prefixes = tuple(skipped_dir_prefixes)
    for base_path in sorted(baseline_files):
        if (
            base_path in seen
            or base_path in rejected_set
            or (skipped_prefixes and base_path.startswith(skipped_prefixes))
            or _is_path_or_ancestor_ignored(base_path, all_rules, is_dir=False)
        ):
            continue
        if len(changes) >= max_diff_entries:
            raise PayloadTooLargeError(
                "sandbox_diff_too_many_entries",
                f"Captured sandbox diff exceeds {max_diff_entries} file entries.",
            )
        changes.append(FileChange(path=base_path, delete=True))
    return WorkspaceDiff(changes=tuple(changes), rejected_paths=tuple(sorted(rejected_set)))


def _prune_ignored_dirs(
    dir_names: list[str],
    rel_dir: str,
    rules: Sequence[_IgnoreRule],
    seen: set[str],
    rejected: list[str],
    skipped_dir_prefixes: list[str],
    *,
    current_root: pathlib.Path,
    resolved_root: pathlib.Path,
) -> None:
    kept: list[str] = []
    for d in sorted(dir_names):
        rel = f"{rel_dir}/{d}" if rel_dir else d
        if _is_invalid_workspace_entry(rel):
            rejected.append(rel)
            skipped_dir_prefixes.append(f"{rel}/")
            continue
        dir_path = current_root / d
        if dir_path.is_symlink():
            try:
                target = dir_path.resolve(strict=True)
                if not target.is_relative_to(resolved_root):
                    rejected.append(rel)
            except OSError, RuntimeError:
                rejected.append(rel)
            seen.add(rel)
            skipped_dir_prefixes.append(f"{rel}/")
            continue
        if not _matches_ignore_rules(rel, rules, is_dir=True):
            kept.append(d)
    dir_names[:] = kept


def _inspect_candidate_file(
    full: pathlib.Path,
    *,
    rel: str,
    resolved_root: pathlib.Path,
    baseline_files: Mapping[str, str],
    baseline_modes: Mapping[str, int] | None,
    max_file_bytes: int,
) -> FileChange | str | None:
    try:
        lst = full.lstat()
    except OSError:
        return "rejected"
    if stat.S_ISLNK(lst.st_mode):
        try:
            target = full.resolve()
            if not target.is_relative_to(resolved_root):
                return "rejected"
        except OSError, RuntimeError:
            return "rejected"
        # In-workspace symlinks skipped cleanly and never committed!
        return "skipped_symlink"
    if not stat.S_ISREG(lst.st_mode) or lst.st_nlink > 1:
        return "rejected"
    if lst.st_size > max_file_bytes:
        raise PayloadTooLargeError(
            "sandbox_file_too_large",
            f"Sandbox file '{rel}' exceeds {max_file_bytes} bytes.",
        )
    data = _read_regular_nofollow(full, max_bytes=max_file_bytes)
    if data is None:
        return "rejected"
    is_exec = bool(lst.st_mode & 0o111)
    if baseline_files.get(rel) == sha256_hex(data):
        base_mode = baseline_modes.get(rel, 0o644) if baseline_modes is not None else 0o644
        if is_exec == bool(base_mode & 0o111):
            return None
    return FileChange(path=rel, content=data, executable=is_exec)


def _assert_path_confined_no_symlinks(base: pathlib.Path, rel: str) -> pathlib.Path:
    """Reject traversal, NULs, backslashes, empty/dot segments, and any symlink component."""
    if not rel or "\x00" in rel or "\\" in rel or _has_utf16_surrogate(rel):
        raise ValidationError("invalid_sandbox_path", f"Invalid sandbox path rejected: {rel!r}")
    parts = rel.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValidationError("invalid_sandbox_path", f"Path traversal rejected: {rel!r}")
    base_resolved = base.resolve()
    cur = base
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValidationError(
                "sandbox_symlink_rejected",
                f"Symlink component rejected inside sandbox path: {rel!r}",
            )
    resolved = cur.resolve()
    if resolved == base_resolved or not resolved.is_relative_to(base_resolved):
        raise ValidationError(
            "sandbox_escape_rejected",
            f"Resolved path escapes sandbox root: {rel!r}",
        )
    return cur


def export_files_from_sandbox_roots(
    *,
    workspace_dir: pathlib.Path,
    tmp_dir: pathlib.Path,
    paths: Sequence[str],
    max_blob_bytes: int,
) -> tuple[ExportedFile, ...]:
    """Stream regular files strictly under `/workspace` or `/tmp` (`O_NOFOLLOW`) for BlobStore."""
    exported: list[ExportedFile] = []
    for raw_path in paths:
        if raw_path.startswith("/workspace/"):
            rel = raw_path[len("/workspace/") :]
            base = workspace_dir
        elif raw_path.startswith("/tmp/"):
            rel = raw_path[len("/tmp/") :]
            base = tmp_dir
        else:
            raise ValidationError(
                "invalid_export_path",
                f"export_paths must start with '/workspace/' or '/tmp/': {raw_path!r}",
            )
        full = _assert_path_confined_no_symlinks(base, rel)
        try:
            lst = full.lstat()
        except OSError as exc:
            raise ValidationError(
                "export_path_missing", f"Export file missing/symlink: {raw_path}"
            ) from exc
        if stat.S_ISLNK(lst.st_mode):
            raise ValidationError("export_path_missing", f"Export file missing/symlink: {raw_path}")
        if not stat.S_ISREG(lst.st_mode) or lst.st_nlink > 1:
            raise ValidationError("export_path_invalid", f"Non-regular export file: {raw_path}")
        if lst.st_size > max_blob_bytes:
            raise PayloadTooLargeError(
                "export_file_too_large",
                f"Export file '{raw_path}' exceeds {max_blob_bytes} bytes.",
            )
        data = _read_regular_nofollow(full, max_bytes=max_blob_bytes)
        if data is None:
            raise ValidationError("export_path_invalid", f"Non-regular export file: {raw_path}")
        exported.append(
            ExportedFile(path=raw_path, data=data, size_bytes=len(data), sha256=sha256_hex(data)),
        )
    return tuple(exported)


_PIPE_CHUNK_BYTES = 16_384
_POST_EXIT_DRAIN_GRACE_SECONDS = 5.0


async def _read_stream_bounded(
    stream: asyncio.StreamReader | None,
    *,
    sink: bytearray,
    max_bytes: int,
    chunk_size: int = _PIPE_CHUNK_BYTES,
) -> None:
    """Drain `stream` incrementally to EOF while retaining at most `max_bytes` in memory."""
    if stream is None:
        return
    limit = max(0, max_bytes)
    while True:
        chunk = await stream.read(chunk_size)
        if not chunk:
            return
        remaining = limit - len(sink)
        if remaining > 0:
            sink.extend(chunk[:remaining])


async def _kill_and_reap_process(
    proc: asyncio.subprocess.Process,
    *,
    kill_process_group: bool,
) -> None:
    """Kill the command process (and its dedicated process group) with bounded wait."""
    if kill_process_group and hasattr(os, "killpg"):
        with contextlib.suppress(OSError, ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(TimeoutError, asyncio.CancelledError, OSError, ProcessLookupError):
            await asyncio.wait_for(proc.wait(), timeout=2.0)


async def _wait_for_returncode_poll(proc: asyncio.subprocess.Process) -> None:
    """Detect main child exit via `proc.returncode` independently of inherited pipe EOF."""
    while proc.returncode is None:
        await asyncio.sleep(0.01)


async def _await_process_exit(
    proc: asyncio.subprocess.Process,
    *,
    timeout_seconds: float,
    cancel_token: CancellationToken | None,
    kill_process_group: bool = False,
) -> tuple[bool, bool]:
    """Wait for `proc` exit, honoring `timeout_seconds`, `cancel_token`, and inherited pipes."""
    if cancel_token is not None and cancel_token.is_cancelled:
        await _kill_and_reap_process(proc, kill_process_group=kill_process_group)
        return False, True
    if proc.returncode is not None:
        return False, False

    wait_task: asyncio.Task[object] = asyncio.create_task(proc.wait())
    poll_task: asyncio.Task[object] = asyncio.create_task(_wait_for_returncode_poll(proc))
    cancel_task: asyncio.Task[object] | None = (
        asyncio.create_task(cancel_token.wait()) if cancel_token is not None else None
    )
    tasks: set[asyncio.Task[object]] = {wait_task, poll_task}
    if cancel_task is not None:
        tasks.add(cancel_task)
    try:
        done, pending = await asyncio.wait(
            tasks,
            timeout=timeout_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if wait_task in done or poll_task in done:
            return False, False
        await _kill_and_reap_process(proc, kill_process_group=kill_process_group)
        was_cancelled = cancel_task is not None and cancel_task in done
        return (not was_cancelled), was_cancelled
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


async def _drain_process_bounded(
    proc: asyncio.subprocess.Process,
    *,
    timeout_seconds: float,
    max_output_bytes: int,
    cancel_token: CancellationToken | None = None,
    kill_process_group: bool = False,
) -> tuple[bytes, bytes, bool, bool]:
    """Wait for `proc` while incrementally draining stdout/stderr into bounded buffers."""
    out_buf = bytearray()
    err_buf = bytearray()
    out_task = asyncio.create_task(
        _read_stream_bounded(proc.stdout, sink=out_buf, max_bytes=max_output_bytes)
    )
    err_task = asyncio.create_task(
        _read_stream_bounded(proc.stderr, sink=err_buf, max_bytes=max_output_bytes)
    )
    timed_out = False
    cancelled = False
    try:
        timed_out, cancelled = await _await_process_exit(
            proc,
            timeout_seconds=timeout_seconds,
            cancel_token=cancel_token,
            kill_process_group=kill_process_group,
        )
        if kill_process_group:
            await _kill_and_reap_process(proc, kill_process_group=True)
        try:
            await asyncio.wait_for(
                asyncio.gather(out_task, err_task),
                timeout=_POST_EXIT_DRAIN_GRACE_SECONDS,
            )
        except TimeoutError:
            out_task.cancel()
            err_task.cancel()
            await asyncio.gather(out_task, err_task, return_exceptions=True)
    finally:
        await _kill_and_reap_process(proc, kill_process_group=kill_process_group)
        for task in (out_task, err_task):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
    return bytes(out_buf), bytes(err_buf), timed_out, cancelled


def _prune_empty_ancestor_dirs(workspace_dir: pathlib.Path, deleted_target: pathlib.Path) -> None:
    """Remove now-empty parent directories inside `workspace_dir` after unlinking deleted files."""
    resolved_root = workspace_dir.resolve()
    cur = deleted_target.parent
    while cur != workspace_dir and cur.resolve() != resolved_root:
        if cur.is_symlink() or not cur.is_dir():
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _prepare_target_for_sync_write(workspace_dir: pathlib.Path, target: pathlib.Path) -> None:
    """Clear obsolete conflicting file/directory nodes along `target` safely without symlinks."""
    rel_parts = target.relative_to(workspace_dir).parts
    cur = workspace_dir
    for part in rel_parts[:-1]:
        cur = cur / part
        try:
            st = cur.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise ValidationError(
                "sandbox_symlink_escape",
                "Symlink ancestor encountered inside sandbox workspace during sync.",
            )
        if not stat.S_ISDIR(st.st_mode):
            cur.unlink()
    try:
        target_st = target.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(target_st.st_mode):
        raise ValidationError(
            "sandbox_symlink_escape",
            "Symlink target encountered inside sandbox workspace during sync.",
        )
    if stat.S_ISDIR(target_st.st_mode):
        shutil.rmtree(target)
    else:
        target.unlink()


def _write_file_exclusive_nofollow(target: pathlib.Path, data: bytes, mode: int) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), mode)
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def sync_workspace_tree_files(
    workspace_dir: pathlib.Path,
    synced_modes: dict[str, int],
    *,
    files: Mapping[str, bytes],
    deleted_paths: Sequence[str],
    file_modes: Mapping[str, int] | None = None,
) -> None:
    """Apply deleted paths, obsolete-directory pruning, and replacement files safely."""
    for rel in deleted_paths:
        target = _assert_path_confined_no_symlinks(workspace_dir, rel)
        try:
            st = target.lstat()
        except FileNotFoundError, NotADirectoryError:
            synced_modes.pop(rel, None)
            continue
        if not stat.S_ISLNK(st.st_mode):
            if stat.S_ISDIR(st.st_mode):
                shutil.rmtree(target)
            else:
                target.unlink()
            _prune_empty_ancestor_dirs(workspace_dir, target)
        synced_modes.pop(rel, None)
    for rel, data in files.items():
        target = _assert_path_confined_no_symlinks(workspace_dir, rel)
        confined_rel = target.relative_to(workspace_dir).as_posix()
        if _is_cbse_forbidden_path(confined_rel):
            continue
        _prepare_target_for_sync_write(workspace_dir, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = file_modes.get(rel) if file_modes is not None else None
        eff_mode = 0o755 if (mode is not None and (mode & 0o111)) else 0o644
        _write_file_exclusive_nofollow(target, data, eff_mode)
        synced_modes[confined_rel] = eff_mode
