"""Pure Dulwich Git tree, diff, search, surgical-edit, and 3-way merge operations."""

from __future__ import annotations

import difflib
import math
import posixpath
import re
import stat
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import yaml
from dulwich.graph import find_merge_base
from dulwich.objects import Blob, Commit, ObjectID, Tree
from dulwich.refs import Ref

from sourdough.foundation.clock import format_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ValidationError,
)
from sourdough.foundation.ports import (
    DiffEntry,
    FileChange,
    GitSearchHit,
    SurgicalEdit,
)
from sourdough.foundation.types import SearchMode, canonical_json_dumps, sha256_hex

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from dulwich.repo import Repo

_NORMAL_FILE_MODE = 0o100644
_EXEC_FILE_MODE = 0o100755
_MERGE_TRAILER_PREFIX = "Sourdough-Merge-Id: "
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)

_STARTER_COMPANY_MD = """# Company Charter

## Purpose
Define the long-term mission, operating boundaries, and strategic priorities of this company.

## Operating Conventions
- Keep `COMPANY.md` concise; store durable domain facts in `memory/<topic>.md`.
- Maintain reusable operating procedures in `skills/<skill-name>/SKILL.md`.
- Prefer deterministic verification in `.sourdough/checks.json` over unverified prose.
"""

_STARTER_CHECKS_JSON = """{
  "version": 1,
  "checks": []
}
"""

_STARTER_LEARNING_SKILL_MD = """---
name: learning
description: Harvest verified outcomes, prune stale crutches, and test one hypothesis at a time.
---

# Continual Learning Procedure

1. Harvest verified outcomes from `(watermark_at, window_end_at]` using `trace_query`.
2. Identify the single highest-leverage bottleneck (reverts, retries, cost spikes, or human stops).
3. Strengthen `.sourdough/**` verifiers when blind spots appear, and prune expired memory or
   obsolete domain skills before adding new complexity.
4. Validate one falsifiable hypothesis per branch before completing the task.
"""

_STARTER_VERIFICATION_SKILL_MD = """---
name: verification
description: Clean-room verification and peer review grounded in executable evidence and diffs.
---

# Verification & Peer Review Procedure

1. Inspect the three-dot diff (`workspace_diff`) against `COMPANY.md` and standing checks.
2. Verify claims against deterministic test and sandbox receipts rather than prose assertions.
3. Attest `approved` or `changes_requested` with concrete file and evidence citations.
"""

_STARTER_FILES: tuple[tuple[str, bytes], ...] = (
    ("COMPANY.md", _STARTER_COMPANY_MD.encode("utf-8")),
    (".sourdough/checks.json", _STARTER_CHECKS_JSON.encode("utf-8")),
    ("skills/learning/SKILL.md", _STARTER_LEARNING_SKILL_MD.encode("utf-8")),
    ("skills/verification/SKILL.md", _STARTER_VERIFICATION_SKILL_MD.encode("utf-8")),
)


def normalize_workspace_path(raw_path: str, *, allow_empty: bool = False) -> str:
    """Validate and normalize a POSIX relative workspace path, rejecting traversal."""
    if "\x00" in raw_path or "\\" in raw_path:
        raise ValidationError(
            "invalid_workspace_path",
            f"Invalid workspace path characters: {raw_path!r}",
            details={"path": raw_path},
        )
    if not raw_path:
        if allow_empty:
            return ""
        raise ValidationError("invalid_workspace_path", "Workspace path must not be empty")
    if raw_path.startswith("/") or raw_path.endswith("/"):
        raise ValidationError(
            "invalid_workspace_path",
            f"Workspace path must be relative without leading/trailing slash: {raw_path!r}",
            details={"path": raw_path},
        )
    for part in raw_path.split("/"):
        if not part or part in {".", ".."}:
            raise ValidationError(
                "invalid_workspace_path",
                f"Workspace path traversal segment rejected: {raw_path!r}",
                details={"path": raw_path},
            )
    normalized = posixpath.normpath(raw_path)
    if normalized in {"", "."} or normalized.startswith("../"):
        raise ValidationError(
            "invalid_workspace_path",
            f"Invalid normalized workspace path: {raw_path!r}",
            details={"path": raw_path},
        )
    return normalized


def is_hard_denied_git_path(normalized_path: str) -> bool:
    """Return True for unconditionally forbidden `.git*` control paths."""
    lower = normalized_path.lower()
    if lower in {".git", ".gitattributes", ".gitmodules"}:
        return True
    return lower.startswith(".git/")


def _safe_company_segment(company_id: str) -> str:
    if not company_id or "/" in company_id or "\\" in company_id or ".." in company_id:
        raise ValidationError("invalid_company_id", f"Invalid company_id: {company_id!r}")
    return company_id


def _ref_bytes(ref_name: str) -> Ref:
    if ref_name.startswith("refs/"):
        return Ref(ref_name.encode("utf-8"))
    return Ref(f"refs/heads/{ref_name}".encode())


def _oid(sha_hex: str) -> ObjectID:
    if not _HEX40_RE.match(sha_hex):
        raise ValidationError(
            "invalid_git_sha",
            f"Invalid Git commit SHA: {sha_hex!r}",
            details={"sha": sha_hex},
        )
    return ObjectID(sha_hex.encode("ascii"))


@dataclass(frozen=True, slots=True)
class _ParsedFrontmatter:
    summary: str | None
    title: str | None
    updated_at: str | None
    expires_at: str | None


def parse_markdown_frontmatter(text: str) -> _ParsedFrontmatter:
    """Parse optional YAML frontmatter metadata safely without raising on prose."""
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        return _ParsedFrontmatter(None, None, None, None)
    try:
        loaded = yaml.safe_load(match.group(1))
    except yaml.YAMLError, ValueError:
        return _ParsedFrontmatter(None, None, None, None)
    if not isinstance(loaded, dict):
        return _ParsedFrontmatter(None, None, None, None)
    return _ParsedFrontmatter(
        summary=_opt_str(loaded.get("summary")),
        title=_opt_str(loaded.get("title")),
        updated_at=_opt_str(loaded.get("updated_at")),
        expires_at=_opt_str(loaded.get("expires_at")),
    )


def _opt_str(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return str(value).strip() or None


def _parse_iso_instant(raw: str) -> datetime | None:
    s = raw.strip()
    if not s:
        return None
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s = f"{s}T00:00:00+00:00"
    elif s.endswith("Z"):
        s = f"{s[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _is_expired_memory(path: str, expires_at: str | None, now_utc_iso: str | None) -> bool:
    if expires_at is None or now_utc_iso is None:
        return False
    if not path.lower().startswith("memory/"):
        return False
    exp_dt = _parse_iso_instant(expires_at)
    now_dt = _parse_iso_instant(now_utc_iso)
    if exp_dt is None or now_dt is None:
        return False
    return exp_dt < now_dt


def _stamp_expired_bytes(path: str, data: bytes, now_utc_iso: str | None) -> bytes:
    if now_utc_iso is None or not path.lower().startswith("memory/"):
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    meta = parse_markdown_frontmatter(text)
    if not _is_expired_memory(path, meta.expires_at, now_utc_iso):
        return data
    date_label = (meta.expires_at or "")[:10]
    banner = f"[EXPIRED as of {date_label} — verify before trusting]\n\n"
    return (banner + text).encode("utf-8")


def _apply_surgical_edits(path: str, original: bytes, edits: Sequence[SurgicalEdit]) -> bytes:
    try:
        text = original.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "binary_file_edit",
            f"Cannot apply surgical text edits to binary file: {path}",
            details={"path": path},
        ) from exc
    for edit in edits:
        if not edit.old_text:
            raise ValidationError(
                "empty_edit_target",
                f"Surgical edit old_text must not be empty for {path}",
                details={"path": path},
            )
        first = text.find(edit.old_text)
        if first == -1:
            raise ConflictError(
                "edit_not_found",
                f"Surgical edit target not found in {path}",
                details={"path": path},
            )
        if text.find(edit.old_text, first + 1) != -1:
            raise ConflictError(
                "ambiguous_edit",
                f"Surgical edit target matched multiple locations in {path}",
                details={"path": path},
            )
        text = text[:first] + edit.new_text + text[first + len(edit.old_text) :]
    return text.encode("utf-8")


def _lookup_tree_entry(
    repo: Repo,
    tree_id: ObjectID,
    normalized_path: str,
) -> tuple[int, ObjectID] | None:
    """Resolve a single normalized POSIX path directly down Git trees in O(depth)."""
    parts = [p for p in normalized_path.split("/") if p]
    if not parts:
        return None
    cur_tree_id = tree_id
    for idx, seg in enumerate(parts):
        tree_obj = repo.object_store[cur_tree_id]
        if not isinstance(tree_obj, Tree):
            return None
        try:
            mode, sha = tree_obj[seg.encode("utf-8")]
        except KeyError:
            return None
        if idx == len(parts) - 1:
            return (mode, sha)
        if not stat.S_ISDIR(mode):
            return None
        cur_tree_id = sha
    return None


def _blob_oid_in_commit(repo: Repo, commit: Commit | None, path: str) -> ObjectID | None:
    if commit is None:
        return None
    entry = _lookup_tree_entry(repo, commit.tree, path)
    if entry is not None and stat.S_ISREG(entry[0]):
        return entry[1]
    return None


def _first_parent_commit(repo: Repo, commit: Commit) -> Commit | None:
    if not commit.parents:
        return None
    parent_obj = repo.object_store[commit.parents[0]]
    return parent_obj if isinstance(parent_obj, Commit) else None


def _resolve_last_commit_times(
    repo: Repo,
    head_commit: Commit,
    target_paths: Sequence[str],
    *,
    max_commit_scan: int,
) -> dict[str, str]:
    """Walk bounded first-parent history to find last-modifying commit UTC timestamp per path."""
    if not target_paths or max_commit_scan <= 0:
        return {}
    remaining: dict[str, ObjectID] = {}
    for path in target_paths:
        oid = _blob_oid_in_commit(repo, head_commit, path)
        if oid is not None:
            remaining[path] = oid
    resolved: dict[str, str] = {}
    cur: Commit | None = head_commit
    scanned = 0
    while cur is not None and remaining and scanned < max_commit_scan:
        scanned += 1
        cur_iso = format_utc(datetime.fromtimestamp(cur.commit_time, tz=UTC))
        parent_commit = _first_parent_commit(repo, cur)
        for path in list(remaining):
            parent_oid = _blob_oid_in_commit(repo, parent_commit, path)
            if parent_oid != remaining[path]:
                resolved[path] = cur_iso
                del remaining[path]
        cur = parent_commit
    return resolved


def _collect_prefix_files_bounded(
    repo: Repo,
    tree_id: ObjectID,
    *,
    prefix: str,
    suffix: str,
    max_files: int,
) -> tuple[list[tuple[str, ObjectID]], bool]:
    """Traverse a Git subtree in deterministic lexicographic order, stopping at `max_files`."""
    selected: list[tuple[str, ObjectID]] = []
    visited = 0
    visit_budget = max(max_files * 16, 4096)
    stack: list[tuple[ObjectID, str]] = [(tree_id, prefix)]
    while stack:
        cur_tid, cur_prefix = stack.pop()
        tree_obj = repo.object_store[cur_tid]
        if not isinstance(tree_obj, Tree):
            continue
        entries = sorted(tree_obj.items(), key=lambda e: e.path)
        subdirs: list[tuple[ObjectID, str]] = []
        for entry in entries:
            visited += 1
            if visited > visit_budget:
                return selected, False
            name = entry.path.decode("utf-8", errors="surrogateescape")
            full = f"{cur_prefix}/{name}" if cur_prefix else name
            if stat.S_ISDIR(entry.mode):
                subdirs.append((entry.sha, full))
            elif stat.S_ISREG(entry.mode):
                if not suffix or full.endswith(suffix):
                    if len(selected) >= max_files:
                        return selected, False
                    selected.append((full, entry.sha))
            else:
                raise ValidationError(
                    "git_unsupported_tree_entry",
                    f"Unsupported Git tree entry mode {oct(entry.mode)} at '{full}'.",
                )
        stack.extend(reversed(subdirs))
    return selected, True


def _collect_tree_files(
    repo: Repo,
    tree_id: ObjectID,
    prefix: str = "",
) -> dict[str, tuple[int, ObjectID]]:
    """Flatten a Git tree into `{normalized_path: (mode, blob_oid)}`."""
    result: dict[str, tuple[int, ObjectID]] = {}
    tree_obj = repo.object_store[tree_id]
    if not isinstance(tree_obj, Tree):
        return result
    for entry in tree_obj.items():
        name = entry.path.decode("utf-8", errors="surrogateescape")
        full = f"{prefix}/{name}" if prefix else name
        if stat.S_ISDIR(entry.mode):
            result.update(_collect_tree_files(repo, entry.sha, full))
        elif stat.S_ISREG(entry.mode):
            result[full] = (entry.mode, entry.sha)
        else:
            raise ValidationError(
                "git_unsupported_tree_entry",
                f"Unsupported Git tree entry mode {oct(entry.mode)} at '{full}'.",
            )
    return result


def _find_path_collisions(paths: Iterable[str]) -> tuple[str, ...]:
    """Return sorted paths involved in ancestor/descendant file-vs-directory collisions."""
    path_set = set(paths)
    colliding: set[str] = set()
    for path in path_set:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            ancestor = "/".join(parts[:depth])
            if ancestor in path_set:
                colliding.add(ancestor)
                colliding.add(path)
    return tuple(sorted(colliding))


def _store_nested_tree(
    repo: Repo,
    files: Mapping[str, tuple[int, ObjectID]],
) -> ObjectID:
    """Build and persist nested Git `Tree` objects from flat file map, rejecting collisions."""
    collisions = _find_path_collisions(files.keys())
    if collisions:
        raise ConflictError(
            "git_path_collision",
            f"Cannot build Git tree with file/directory collision: {', '.join(collisions)}",
        )
    nested: dict[str, object] = {}
    for path, pair in files.items():
        parts = path.split("/")
        cursor = nested
        for part in parts[:-1]:
            child = cursor.get(part)
            if child is None:
                child = {}
                cursor[part] = child
            elif not isinstance(child, dict):
                raise ConflictError(
                    "git_path_collision",
                    f"Path '{path}' collides with existing file '{part}'.",
                )
            cursor = child
        leaf = parts[-1]
        if isinstance(cursor.get(leaf), dict):
            raise ConflictError(
                "git_path_collision",
                f"File '{path}' collides with existing directory '{leaf}'.",
            )
        cursor[leaf] = pair
    return _write_tree_node(repo, nested)


def _write_tree_node(repo: Repo, node: Mapping[str, object]) -> ObjectID:
    tree = Tree()
    for name, value in sorted(node.items()):
        name_bytes = name.encode("utf-8", errors="surrogateescape")
        if isinstance(value, dict):
            sub_id = _write_tree_node(repo, value)
            tree.add(name_bytes, stat.S_IFDIR, sub_id)
        elif isinstance(value, tuple):
            mode, blob_id = value
            tree.add(name_bytes, mode, blob_id)
    repo.object_store.add_object(tree)
    return tree.id


def _strip_reserved_merge_trailers(message: str) -> str:
    """Remove any free-form lines imitating the server-owned `Sourdough-Merge-Id:` trailer."""
    prefix_low = _MERGE_TRAILER_PREFIX.strip().lower()
    kept = [
        line for line in message.splitlines() if not line.strip().lower().startswith(prefix_low)
    ]
    return "\n".join(kept).rstrip("\n")


def _extract_authoritative_merge_id(msg_text: str) -> str | None:
    """Read `Sourdough-Merge-Id` strictly from the commit's terminal trailer block."""
    trimmed = msg_text.rstrip()
    if not trimmed:
        return None
    last_para = trimmed.split("\n\n")[-1]
    trailer_lines = [line.strip() for line in last_para.splitlines() if line.strip()]
    if not trailer_lines:
        return None
    final_line = trailer_lines[-1]
    if not final_line.startswith(_MERGE_TRAILER_PREFIX):
        return None
    merge_id = final_line[len(_MERGE_TRAILER_PREFIX) :].strip()
    return merge_id or None


def _make_commit(
    repo: Repo,
    tree_id: ObjectID,
    parents: list[ObjectID],
    *,
    author_name: str,
    author_email: str,
    message: str,
    timestamp: int | None = None,
    authoritative_merge_id: str | None = None,
) -> Commit:
    commit = Commit()
    commit.tree = tree_id
    commit.parents = parents
    ident = f"{author_name} <{author_email}>".encode()
    commit.author = ident
    commit.committer = ident
    now_ts = int(time.time()) if timestamp is None else timestamp
    commit.author_time = now_ts
    commit.commit_time = now_ts
    commit.author_timezone = 0
    commit.commit_timezone = 0
    commit.encoding = b"UTF-8"
    if authoritative_merge_id is not None:
        final_msg = _append_merge_trailer(message, authoritative_merge_id)
    else:
        clean_msg = _strip_reserved_merge_trailers(message)
        final_msg = f"{clean_msg}\n" if clean_msg else "\n"
    commit.message = final_msg.encode("utf-8")
    repo.object_store.add_object(commit)
    return commit


def _diff_digest(entries: Sequence[DiffEntry]) -> str:
    payload = [
        [e.path, e.mode, e.base_blob_sha, e.head_blob_sha]
        for e in sorted(entries, key=lambda item: item.path.encode("utf-8", "surrogateescape"))
    ]
    return sha256_hex(canonical_json_dumps(payload).encode("utf-8", "surrogateescape"))


def _unified_diff_for_entry(
    repo: Repo,
    entry: DiffEntry,
    *,
    max_bytes: int = 256 * 1024,
) -> str:
    base_bytes = (
        repo.object_store[_oid(entry.base_blob_sha)].as_raw_string()
        if entry.base_blob_sha is not None
        else b""
    )
    head_bytes = (
        repo.object_store[_oid(entry.head_blob_sha)].as_raw_string()
        if entry.head_blob_sha is not None
        else b""
    )
    if b"\x00" in base_bytes or b"\x00" in head_bytes:
        return f"Binary files a/{entry.path} and b/{entry.path} differ\n"
    if len(base_bytes) > max_bytes or len(head_bytes) > max_bytes:
        return f"Diff omitted for large file {entry.path}\n"
    try:
        base_lines = base_bytes.decode("utf-8").splitlines(keepends=True)
        head_lines = head_bytes.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return f"Binary files a/{entry.path} and b/{entry.path} differ\n"
    raw_diff = difflib.unified_diff(
        base_lines,
        head_lines,
        fromfile=f"a/{entry.path}",
        tofile=f"b/{entry.path}",
    )
    rendered: list[str] = []
    for line in raw_diff:
        if line.endswith("\n"):
            rendered.append(line)
        else:
            rendered.append(f"{line}\n\\ No newline at end of file\n")
    return "".join(rendered)


def _score_ranked_doc(
    path: str,
    text: str,
    meta: _ParsedFrontmatter,
    terms: Sequence[str],
) -> tuple[float, int, str]:
    """Compute BM25-inspired boosted score and best matching line."""
    lines = text.splitlines()
    lower_path = path.lower()
    summary_text = f"{meta.title or ''} {meta.summary or ''}".lower()
    lower_body = text.lower()
    score = 0.0
    for term in terms:
        if term in lower_path:
            score += 3.0
        if term in summary_text:
            score += 2.5
        tf = lower_body.count(term)
        if tf > 0:
            score += 1.0 + math.log1p(tf)
    if score <= 0.0:
        return 0.0, 1, ""
    best_line = 1
    best_snippet = lines[0][:240] if lines else ""
    best_line_score = -1.0
    for idx, line in enumerate(lines, start=1):
        low = line.lower()
        hits = sum(1 for t in terms if t in low)
        if hits == 0:
            continue
        boost = 2.0 if line.lstrip().startswith("#") else 1.0
        line_score = hits * boost
        if line_score > best_line_score:
            best_line_score = line_score
            best_line = idx
            best_snippet = line.strip()[:240]
    if best_line_score > 0 and best_snippet.startswith("#"):
        score += 2.0
    return score, best_line, best_snippet


def _search_exact_lines(text: str, needle_folded: str) -> tuple[int, str] | None:
    if not needle_folded:
        return None
    for idx, line in enumerate(text.splitlines(), start=1):
        if needle_folded in line.casefold():
            return idx, line.strip()[:240]
    return None


def _is_ancestor(repo: Repo, ancestor_oid: ObjectID, descendant_oid: ObjectID) -> bool:
    if ancestor_oid == descendant_oid:
        return True
    bases = find_merge_base(repo, [ancestor_oid, descendant_oid])
    return ancestor_oid in bases


def _merge_base(repo: Repo, left: ObjectID, right: ObjectID) -> ObjectID | None:
    """Require a single best common ancestor, independent of timestamp ordering."""
    bases = find_merge_base(repo, [left, right])
    if not bases:
        return None
    # Same-second commits can leave redundant older ancestors in the result.
    # A unique best base must descend from every other candidate.
    best = bases[0]
    for candidate in bases[1:]:
        if _is_ancestor(repo, best, candidate):
            best = candidate
    if not all(_is_ancestor(repo, candidate, best) for candidate in bases):
        raise ConflictError(
            "criss_cross_merge_ambiguous",
            "Multiple merge bases remain after excluding redundant ancestors.",
        )
    return best


def _filter_paths(paths: Sequence[str], prefix: str) -> list[str]:
    if not prefix:
        return list(paths)
    prefix_slash = f"{prefix}/"
    return [p for p in paths if p == prefix or p.startswith(prefix_slash)]


def _scan_search_candidates(
    repo: Repo,
    files: Mapping[str, tuple[int, ObjectID]],
    candidates: Sequence[str],
    *,
    query: str,
    mode: SearchMode,
    max_files: int,
    max_bytes: int,
    timeout_ms: int,
    now_utc_iso: str | None,
) -> tuple[list[GitSearchHit], bool]:
    terms = _TOKEN_RE.findall(query.lower()) if mode == "ranked" else []
    exact_needle = query.casefold() if mode == "exact" else None
    deadline = time.monotonic() + (max(1, timeout_ms) / 1000.0)
    hits: list[GitSearchHit] = []
    scanned_files = 0
    scanned_bytes = 0
    coverage_complete = True

    for path in candidates:
        if scanned_files >= max_files or time.monotonic() > deadline:
            coverage_complete = False
            break
        scanned_files += 1
        blob = repo.object_store[files[path][1]]
        raw = blob.as_raw_string()
        if b"\x00" in raw:
            continue
        if scanned_bytes + len(raw) > max_bytes:
            coverage_complete = False
            continue
        scanned_bytes += len(raw)
        hit = _match_single_doc(
            path,
            raw,
            mode=mode,
            terms=terms,
            exact_needle=exact_needle,
            now_utc_iso=now_utc_iso,
        )
        if hit is not None:
            hits.append(hit)
    return hits, coverage_complete


def _match_single_doc(
    path: str,
    raw: bytes,
    *,
    mode: SearchMode,
    terms: Sequence[str],
    exact_needle: str | None,
    now_utc_iso: str | None,
) -> GitSearchHit | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    meta = parse_markdown_frontmatter(text)
    expired = _is_expired_memory(path, meta.expires_at, now_utc_iso)
    if mode == "exact" and exact_needle is not None:
        matched = _search_exact_lines(text, exact_needle)
        if matched is None:
            return None
        line_no, snippet = matched
        score = 1.0
    else:
        if not terms:
            return None
        score, line_no, snippet = _score_ranked_doc(path, text, meta, terms)
        if score <= 0.0:
            return None
    if expired and meta.expires_at is not None:
        snippet = f"[EXPIRED as of {meta.expires_at[:10]}] {snippet}"
    return GitSearchHit(
        path=path,
        line_number=line_no,
        snippet=snippet,
        score=score,
        updated_at=meta.updated_at,
        expires_at=meta.expires_at,
        expired=expired,
    )


def _build_diff_entries(
    base_files: Mapping[str, tuple[int, ObjectID]],
    head_files: Mapping[str, tuple[int, ObjectID]],
) -> tuple[DiffEntry, ...]:
    entries: list[DiffEntry] = []
    for path in sorted(set(base_files) | set(head_files)):
        base_pair = base_files.get(path)
        head_pair = head_files.get(path)
        if base_pair == head_pair:
            continue
        if base_pair is None and head_pair is not None:
            entries.append(
                DiffEntry(
                    path=path,
                    mode=head_pair[0],
                    base_blob_sha=None,
                    head_blob_sha=head_pair[1].decode("ascii"),
                    status="added",
                ),
            )
        elif head_pair is None and base_pair is not None:
            entries.append(
                DiffEntry(
                    path=path,
                    mode=base_pair[0],
                    base_blob_sha=base_pair[1].decode("ascii"),
                    head_blob_sha=None,
                    status="deleted",
                ),
            )
        elif base_pair is not None and head_pair is not None:
            entries.append(
                DiffEntry(
                    path=path,
                    mode=head_pair[0],
                    base_blob_sha=base_pair[1].decode("ascii"),
                    head_blob_sha=head_pair[1].decode("ascii"),
                    status="modified",
                ),
            )
    return tuple(entries)


def _resolve_commit_base(
    repo: Repo,
    *,
    branch: str,
    current_oid: ObjectID | None,
    expected_head_sha: str | None,
) -> tuple[ObjectID | None, dict[str, tuple[int, ObjectID]], bool]:
    if current_oid is not None:
        if expected_head_sha is not None and current_oid.decode("ascii") != expected_head_sha:
            raise ConflictError(
                "git_cas_conflict",
                f"Branch {branch} moved concurrently",
                details={"branch": branch},
            )
        commit_obj = repo.object_store[current_oid]
        if not isinstance(commit_obj, Commit):
            raise ValidationError("corrupt_git_commit", f"Corrupt commit on {branch}")
        return current_oid, _collect_tree_files(repo, commit_obj.tree), False

    if expected_head_sha is None:
        return None, {}, True
    base_oid = _oid(expected_head_sha)
    if base_oid not in repo.object_store:
        raise NotFoundError(
            "git_commit_not_found",
            f"Base commit not found: {expected_head_sha}",
            details={"expected_head_sha": expected_head_sha},
        )
    base_obj = repo.object_store[base_oid]
    if not isinstance(base_obj, Commit):
        raise ValidationError(
            "git_object_not_commit",
            f"Base object is not a commit: {expected_head_sha}",
        )
    return base_oid, _collect_tree_files(repo, base_obj.tree), True


def _apply_changes_to_files(
    repo: Repo,
    files: dict[str, tuple[int, ObjectID]],
    changes: Sequence[FileChange],
    *,
    max_file_bytes: int,
    max_commit_diff_bytes: int,
) -> None:
    total_written = 0
    for change in changes:
        norm = normalize_workspace_path(change.path)
        if is_hard_denied_git_path(norm):
            raise AuthorizationError(
                "hard_denied_path",
                f"Hard-denied Git control path: {norm}",
                details={"path": norm},
            )
        if change.delete:
            files.pop(norm, None)
            continue
        new_bytes = _resolve_new_file_bytes(repo, files, norm, change)
        if len(new_bytes) > max_file_bytes:
            raise PayloadTooLargeError(
                "file_too_large",
                f"File {norm} exceeds max_file_bytes ({len(new_bytes)} > {max_file_bytes})",
                details={"path": norm, "size_bytes": len(new_bytes)},
            )
        total_written += len(new_bytes)
        if total_written > max_commit_diff_bytes:
            raise PayloadTooLargeError(
                "commit_too_large",
                f"Commit exceeds max_commit_diff_bytes ({total_written} > {max_commit_diff_bytes})",
                details={"total_bytes": total_written},
            )
        blob = Blob.from_string(new_bytes)
        repo.object_store.add_object(blob)
        prev_mode = files[norm][0] if norm in files else _NORMAL_FILE_MODE
        if change.executable is True:
            mode = _EXEC_FILE_MODE
        elif change.executable is False:
            mode = _NORMAL_FILE_MODE
        else:
            mode = _EXEC_FILE_MODE if prev_mode == _EXEC_FILE_MODE else _NORMAL_FILE_MODE
        files[norm] = (mode, blob.id)


def _resolve_new_file_bytes(
    repo: Repo,
    files: Mapping[str, tuple[int, ObjectID]],
    norm: str,
    change: FileChange,
) -> bytes:
    if change.edits:
        existing_pair = files.get(norm)
        if existing_pair is None:
            raise NotFoundError(
                "workspace_file_not_found",
                f"Cannot apply surgical edit to missing file: {norm}",
                details={"path": norm},
            )
        original = repo.object_store[existing_pair[1]].as_raw_string()
        return _apply_surgical_edits(norm, original, change.edits)
    if change.content is None:
        raise ValidationError(
            "invalid_file_change",
            f"FileChange for {norm} requires content, edits, or delete=True",
            details={"path": norm},
        )
    return change.content


def _cas_update_ref(
    repo: Repo,
    branch_ref: Ref,
    *,
    new_oid: ObjectID,
    expected_oid: ObjectID | None,
    is_lazy_new: bool,
) -> None:
    if is_lazy_new:
        if not repo.refs.add_if_new(branch_ref, new_oid):
            raise ConflictError("git_cas_conflict", "Branch was created concurrently")
        return
    if expected_oid is None or not repo.refs.set_if_equals(branch_ref, expected_oid, new_oid):
        raise ConflictError("git_cas_conflict", "Branch moved concurrently")


def _run_three_way(
    repo: Repo,
    ours_commit: Commit,
    theirs_commit: Commit,
) -> tuple[ObjectID, tuple[str, ...]]:
    base_oid = _merge_base(repo, ours_commit.id, theirs_commit.id)
    base_commit: Commit | None = None
    if base_oid is not None:
        raw_base = repo.object_store[base_oid]
        if isinstance(raw_base, Commit):
            base_commit = raw_base
    return _merge_file_trees(
        repo,
        base_commit=base_commit,
        ours_commit=ours_commit,
        theirs_commit=theirs_commit,
    )


def _merge_file_trees(
    repo: Repo,
    *,
    base_commit: Commit | None,
    ours_commit: Commit,
    theirs_commit: Commit,
) -> tuple[ObjectID, tuple[str, ...]]:
    """Run exact file-level 3-way merge so conflicts always report precise file paths."""
    base_files = _collect_tree_files(repo, base_commit.tree) if base_commit is not None else {}
    ours_files = _collect_tree_files(repo, ours_commit.tree)
    theirs_files = _collect_tree_files(repo, theirs_commit.tree)

    merged: dict[str, tuple[int, ObjectID]] = {}
    conflicts: list[str] = []
    for path in sorted(set(base_files) | set(ours_files) | set(theirs_files)):
        outcome = _merge_single_path(
            repo,
            path,
            base_files.get(path),
            ours_files.get(path),
            theirs_files.get(path),
        )
        if outcome == "conflict":
            conflicts.append(path)
        elif isinstance(outcome, tuple):
            merged[path] = outcome
    collisions = _find_path_collisions(merged.keys())
    if collisions:
        conflicts.extend(c for c in collisions if c not in conflicts)
    if conflicts:
        return ours_commit.tree, tuple(sorted(conflicts))
    return _store_nested_tree(repo, merged), ()


def _line_edits_from_base(
    base_lines: list[bytes], target_lines: list[bytes]
) -> list[tuple[int, int, list[bytes]]]:
    sm = difflib.SequenceMatcher(a=base_lines, b=target_lines, autojunk=False)
    return [
        (i1, i2, target_lines[j1:j2]) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"
    ]


def _ends_unterminated(lines: list[bytes]) -> bool:
    return bool(lines) and not lines[-1].endswith((b"\n", b"\r"))


def _apply_combined_line_edits(
    base_lines: list[bytes],
    combined: list[tuple[int, int, list[bytes], str]],
) -> tuple[bytes, bool]:
    out: list[bytes] = []
    cursor = 0
    idx = 0
    while idx < len(combined):
        i1, i2, repl, side = combined[idx]
        if i1 < cursor:
            return b"", True
        if idx + 1 < len(combined):
            ni1, ni2, nrepl, nside = combined[idx + 1]
            overlapping = side != nside and (ni1 < i2 or (ni1 == i1 and ni2 == i2))
            if overlapping:
                if i1 == ni1 and i2 == ni2 and repl == nrepl:
                    if _ends_unterminated(out) and (base_lines[cursor:i1] or repl):
                        return b"", True
                    out.extend(base_lines[cursor:i1])
                    out.extend(repl)
                    cursor = i2
                    idx += 2
                    continue
                return b"", True
        gap = base_lines[cursor:i1]
        if _ends_unterminated(out) and (gap or repl):
            return b"", True
        out.extend(gap)
        if _ends_unterminated(out) and repl:
            return b"", True
        out.extend(repl)
        cursor = i2
        idx += 1
    tail = base_lines[cursor:]
    if _ends_unterminated(out) and tail:
        return b"", True
    out.extend(tail)
    return b"".join(out), False


def _three_way_merge_bytes(
    base_bytes: bytes, ours_bytes: bytes, theirs_bytes: bytes
) -> tuple[bytes, bool]:
    """Pure-stdlib deterministic 3-way line merger (fail-closed on binary or overlapping edits)."""
    if ours_bytes == theirs_bytes or theirs_bytes == base_bytes:
        return ours_bytes, False
    if ours_bytes == base_bytes:
        return theirs_bytes, False
    if not base_bytes or b"\x00" in base_bytes or b"\x00" in ours_bytes or b"\x00" in theirs_bytes:
        return b"", True
    base_lines = base_bytes.splitlines(keepends=True)
    ours_edits = _line_edits_from_base(base_lines, ours_bytes.splitlines(keepends=True))
    theirs_edits = _line_edits_from_base(base_lines, theirs_bytes.splitlines(keepends=True))
    combined = sorted(
        [(i1, i2, repl, "ours") for i1, i2, repl in ours_edits]
        + [(i1, i2, repl, "theirs") for i1, i2, repl in theirs_edits],
        key=lambda item: (item[0], item[1]),
    )
    return _apply_combined_line_edits(base_lines, combined)


def _merge_file_mode(base_mode: int | None, ours_mode: int, theirs_mode: int) -> int | None:
    if ours_mode == theirs_mode:
        return ours_mode
    if not (stat.S_ISREG(ours_mode) and stat.S_ISREG(theirs_mode)):
        return None
    if base_mode is None or not stat.S_ISREG(base_mode):
        return None
    if ours_mode == base_mode:
        return theirs_mode
    if theirs_mode == base_mode:
        return ours_mode
    return None


def _merge_blob_oid(
    repo: Repo,
    base_pair: tuple[int, ObjectID] | None,
    ours_pair: tuple[int, ObjectID],
    theirs_pair: tuple[int, ObjectID],
) -> ObjectID | None:
    ours_blob = _blob_or_none(repo, ours_pair)
    theirs_blob = _blob_or_none(repo, theirs_pair)
    if ours_blob is None or theirs_blob is None:
        return None
    base_oid = base_pair[1] if base_pair is not None else None
    if ours_pair[1] == theirs_pair[1] or theirs_pair[1] == base_oid:
        return ours_pair[1]
    if ours_pair[1] == base_oid:
        return theirs_pair[1]
    base_blob = _blob_or_none(repo, base_pair)
    merged_bytes, had_conflict = _three_way_merge_bytes(
        base_blob.data if base_blob is not None else b"",
        ours_blob.data,
        theirs_blob.data,
    )
    if had_conflict:
        return None
    new_blob = Blob.from_string(merged_bytes)
    repo.object_store.add_object(new_blob)
    return new_blob.id


def _merge_single_path(
    repo: Repo,
    path: str,
    base_pair: tuple[int, ObjectID] | None,
    ours_pair: tuple[int, ObjectID] | None,
    theirs_pair: tuple[int, ObjectID] | None,
) -> tuple[int, ObjectID] | str | None:
    _ = path
    if ours_pair == theirs_pair:
        return ours_pair
    if ours_pair == base_pair:
        return theirs_pair
    if theirs_pair == base_pair:
        return ours_pair
    if ours_pair is None or theirs_pair is None:
        return "conflict"
    merged_mode = _merge_file_mode(
        base_pair[0] if base_pair is not None else None,
        ours_pair[0],
        theirs_pair[0],
    )
    if merged_mode is None:
        return "conflict"
    merged_oid = _merge_blob_oid(repo, base_pair, ours_pair, theirs_pair)
    if merged_oid is None:
        return "conflict"
    return (merged_mode, merged_oid)


def _blob_or_none(repo: Repo, pair: tuple[int, ObjectID] | None) -> Blob | None:
    if pair is None:
        return None
    obj = repo.object_store[pair[1]]
    return obj if isinstance(obj, Blob) else None


def _resolve_revert_parent(repo: Repo, target_commit: Commit, parent_number: int) -> Commit:
    if parent_number < 1:
        raise ValidationError(
            "invalid_revert_parent",
            f"Revert parent_number must be >= 1, got {parent_number}.",
        )
    if target_commit.parents:
        if parent_number > len(target_commit.parents):
            raise ValidationError(
                "invalid_revert_parent",
                f"Commit has {len(target_commit.parents)} parent(s); "
                f"parent_number={parent_number} is out of range.",
            )
        parent_obj = repo.object_store[target_commit.parents[parent_number - 1]]
        if not isinstance(parent_obj, Commit):
            raise ValidationError("invalid_revert_parent", "Target parent is not a Git commit.")
        return parent_obj
    if parent_number != 1:
        raise ValidationError(
            "invalid_revert_parent",
            f"Root commit has no parent {parent_number}.",
        )
    empty_tree = Tree()
    repo.object_store.add_object(empty_tree)
    return _make_commit(
        repo,
        empty_tree.id,
        [],
        author_name="Sourdough System",
        author_email="system@sourdough.local",
        message="Empty parent synthetic root\n",
        timestamp=0,
    )


def _append_merge_trailer(message: str, merge_id: str) -> str:
    body = _strip_reserved_merge_trailers(message)
    trailer = f"{_MERGE_TRAILER_PREFIX}{merge_id}"
    return f"{body}\n\n{trailer}\n" if body else f"{trailer}\n"
