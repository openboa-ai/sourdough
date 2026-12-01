"""Zone 1 isolated 4-phase Dreaming pipeline, staging gateway, validation gate, and memory rollback.

Zero SQLite access, zero CompanyVault imports, zero direct external tool egress.
All Dream consolidation occurs inside ``<desk_root>/.harness/scratch/<run_id>/dream_staging/``
and is atomically committed into live memory only when all 6 pre-commit validation checks pass.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import shutil
import stat
import threading
from collections.abc import Callable, Mapping
from hashlib import sha256
from pathlib import Path
from time import time_ns
from typing import Any

from ..errors import AuthorizationRefused, ConflictRefused, DomainRefused
from ..foundation import desk_fs
from ..foundation.contracts import (
    ActionHints,
    CapabilityCatalog,
    CapabilitySpec,
    DeskHandle,
    GatewayResponse,
    InboxItem,
    RunOutcome,
    RuntimeBinding,
)
from ..foundation.logging_utils import get_logger, log_scrubbed
from ..foundation.patterns import (
    normalize_provider_name as _normalize_dream_provider,
)
from .adapters.protocol import ShiftRequest, invoke_adapter_shift
from .adapters.registry import AdapterRegistry

_LOGGER = get_logger("agent.dreamer")
_PENDING_COMMIT_FILENAME = "pending_commit.json"
_MAX_VERSION_SNAPSHOTS = 5
_MAX_STAGED_SESSIONS = 20
_MAX_STAGED_SESSIONS_BYTES = 2_097_152
_SHRINKAGE_MIN_PRE_BYTES = 500
_SHRINKAGE_MIN_RETENTION_RATIO = 0.60
_MUTABLE_MEMORY_SUBDIRS = ("topics", "tasks", "procedures")

_STAGING_CAPABILITIES = CapabilityCatalog(
    authorized=(
        CapabilitySpec(
            action="stage.read",
            description=(
                "Read staged MEMORY.md, memory/**, .harness/sessions/<key>.jsonl, or "
                "offloaded .harness/logs/<run_id>/<call_id>.txt inside dream_staging."
            ),
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset_line": {"type": "integer", "minimum": 1},
                    "max_lines": {"type": "integer", "minimum": 1, "maximum": 500},
                    "offset_char": {"type": "integer", "minimum": 0},
                    "max_chars": {"type": "integer", "minimum": 1, "maximum": 4096},
                },
                "required": ["path"],
            },
            resource_patterns=("stage:*",),
        ),
        CapabilitySpec(
            action="stage.write",
            description=(
                "Write or append staged MEMORY.md (<=200L/24KiB) or "
                "memory/{topics,tasks,procedures}/<slug>.md inside dream_staging."
            ),
            hints=ActionHints(read_only=False),
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "mode": {"type": "string", "enum": ["replace", "append"]},
                    "expected_sha256": {"type": ["string", "null"]},
                },
                "required": ["path", "content"],
            },
            resource_patterns=("stage:*",),
        ),
        CapabilitySpec(
            action="stage.list",
            description="List files inside dream_staging filtered by optional prefix.",
            hints=ActionHints(read_only=True, idempotent=True),
            input_schema={
                "type": "object",
                "properties": {"prefix": {"type": "string"}},
            },
            resource_patterns=("stage:*",),
        ),
        CapabilitySpec(
            action="stage.delete",
            description=(
                "Delete a completed staged file under memory/{topics,tasks,procedures}/<slug>.md "
                "inside dream_staging."
            ),
            hints=ActionHints(read_only=False, destructive=True),
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            resource_patterns=("stage:*",),
        ),
    ),
    requestable_actions=(),
)


_CLI_DREAM_ADAPTERS = frozenset({"codex_cli", "gemini_cli"})


def _resolve_dream_binding(
    binding: RuntimeBinding,
    *,
    adapter_registry: AdapterRegistry | None = None,
    desk_root: Path | None = None,
) -> RuntimeBinding:
    """Resolve the Dream shift binding on the employee's own model, using native CLI MCP bridge when available."""
    raw_adapter = binding.adapter.strip().lower()
    if raw_adapter == "scripted" or binding.provider.strip().lower() == "scripted":
        return binding
    if raw_adapter in _CLI_DREAM_ADAPTERS and adapter_registry is not None:
        try:
            adapter = adapter_registry.resolve(raw_adapter)
        except DomainRefused:
            adapter = None
        if adapter is not None:
            check_fn = getattr(adapter, "is_runtime_available", None)
            if not callable(check_fn) or bool(check_fn(desk_root)):
                return RuntimeBinding(
                    provider=binding.provider,
                    model=binding.model,
                    adapter=raw_adapter,
                    profile_id=binding.profile_id,
                )
    norm_provider = _normalize_dream_provider(binding.provider)
    return RuntimeBinding(
        provider=norm_provider,
        model=binding.model,
        adapter="company_proxy",
        profile_id=binding.profile_id,
    )


def _read_staged_session(
    staging_dir: Path,
    relpath: str,
    *,
    offset_line: int = 1,
    max_lines: int = 200,
    offset_char: int | None = None,
    max_chars: int | None = None,
) -> dict[str, Any]:
    parts = relpath.strip().split("/")
    if (
        len(parts) != 3
        or parts[0] != ".harness"
        or parts[1] != "sessions"
        or not parts[2].endswith(".jsonl")
    ):
        raise DomainRefused(f"Unsupported staging session path: {relpath!r}")
    desk_fs.validate_safe_name(parts[2][:-6], "session_key")
    if (
        isinstance(offset_line, bool)
        or not isinstance(offset_line, int)
        or offset_line < 1
    ):
        raise DomainRefused("offset_line must be an integer >= 1")
    if (
        isinstance(max_lines, bool)
        or not isinstance(max_lines, int)
        or max_lines < 1
        or max_lines > desk_fs.READ_MAX_LINES
    ):
        raise DomainRefused(
            f"max_lines must be an integer between 1 and {desk_fs.READ_MAX_LINES}"
        )
    use_char_window = offset_char is not None or max_chars is not None
    start_char = 0
    limit_chars = desk_fs.READ_MAX_CHARS
    if use_char_window:
        start_char = 0 if offset_char is None else offset_char
        limit_chars = desk_fs.READ_MAX_CHARS if max_chars is None else max_chars
        if (
            isinstance(start_char, bool)
            or not isinstance(start_char, int)
            or start_char < 0
        ):
            raise DomainRefused("offset_char must be an integer >= 0")
        if (
            isinstance(limit_chars, bool)
            or not isinstance(limit_chars, int)
            or not (1 <= limit_chars <= desk_fs.READ_MAX_CHARS)
        ):
            raise DomainRefused(
                f"max_chars must be an integer between 1 and {desk_fs.READ_MAX_CHARS}"
            )
    target = desk_fs.resolve_contained_path(staging_dir, relpath)
    if not target.exists():
        raise DomainRefused(f"Staged session file not found: {relpath}")
    text = desk_fs.read_text_strict(staging_dir, target, label=relpath)
    if use_char_window:
        total_chars = len(text)
        chunk = text[start_char : start_char + limit_chars]
        has_more = (start_char + len(chunk)) < total_chars
        return {
            "path": relpath,
            "kind": "session",
            "offset_char": start_char,
            "returned_chars": len(chunk),
            "total_chars": total_chars,
            "has_more": has_more,
            "truncated": has_more,
            "sha256": sha256(text.encode("utf-8")).hexdigest(),
            "content": chunk,
        }
    all_lines = text.splitlines()
    start_idx = offset_line - 1
    selected = all_lines[start_idx : start_idx + max_lines]
    has_more = (start_idx + len(selected)) < len(all_lines)
    return {
        "path": relpath,
        "kind": "session",
        "offset_line": offset_line,
        "returned_lines": len(selected),
        "total_lines": len(all_lines),
        "has_more": has_more,
        "truncated": has_more,
        "sha256": sha256(text.encode("utf-8")).hexdigest(),
        "content": "\n".join(selected),
    }


class _StagingGatewayClient:
    """In-process GatewayClient exposing ONLY stage.{read,write,list,delete} against dream_staging."""

    def __init__(
        self,
        staging_dir: Path,
        *,
        cancel_event: threading.Event | None = None,
        preempt_check: Callable[[], bool] | None = None,
    ) -> None:
        self._staging_dir = staging_dir.absolute()
        self._cancel_event = cancel_event
        self._preempt_check = preempt_check

    @property
    def staging_dir(self) -> Path:
        return self._staging_dir

    def list_capabilities(self) -> CapabilityCatalog:
        return _STAGING_CAPABILITIES

    def call(
        self,
        action: str,
        args: Mapping[str, Any],
        *,
        call_id: str,
        idempotency_key: str | None = None,
    ) -> GatewayResponse:
        _ = idempotency_key
        if (self._cancel_event is not None and self._cancel_event.is_set()) or (
            self._preempt_check is not None and self._preempt_check()
        ):
            if self._cancel_event is not None:
                self._cancel_event.set()
            return GatewayResponse(
                ok=False,
                call_id=call_id,
                code="paused",
                error_message="Dream shift preempted by higher-priority company work",
            )
        clean_action = (action or "").strip()
        arg_map = dict(args or {})
        try:
            if clean_action == "stage.read":
                path = arg_map.get("path")
                if not isinstance(path, str) or not path.strip():
                    raise DomainRefused("stage.read requires string path")
                offset_line = (
                    1 if arg_map.get("offset_line") is None else arg_map["offset_line"]
                )
                max_lines = (
                    200 if arg_map.get("max_lines") is None else arg_map["max_lines"]
                )
                offset_char = arg_map.get("offset_char")
                max_chars = arg_map.get("max_chars")
                norm = path.strip()
                if norm.startswith(".harness/sessions/"):
                    data = _read_staged_session(
                        self._staging_dir,
                        norm,
                        offset_line=offset_line,
                        max_lines=max_lines,
                        offset_char=offset_char,
                        max_chars=max_chars,
                    )
                else:
                    data = desk_fs.read_private_file(
                        self._staging_dir,
                        norm,
                        offset_line=offset_line,
                        max_lines=max_lines,
                        offset_char=offset_char,
                        max_chars=max_chars,
                    )
                return GatewayResponse(ok=True, call_id=call_id, code="ok", data=data)

            if clean_action == "stage.write":
                path = arg_map.get("path")
                content = arg_map.get("content")
                if not isinstance(path, str) or not path.strip():
                    raise DomainRefused("stage.write requires string path")
                if not isinstance(content, str):
                    raise DomainRefused("stage.write requires string content")
                norm, kind = desk_fs.validate_memory_relpath(path, mode="write")
                if kind == "episode":
                    raise AuthorizationRefused(
                        f"Daily episodic logs are read-only during Dreaming: {norm}"
                    )
                mode = (
                    "replace" if arg_map.get("mode") is None else str(arg_map["mode"])
                )
                expected_sha = arg_map.get("expected_sha256")
                data = desk_fs.write_private_file(
                    self._staging_dir,
                    norm,
                    content,
                    mode=mode,
                    expected_sha256=expected_sha,
                    scrub_fn=desk_fs.scrub_secret_patterns_with_count,
                )
                return GatewayResponse(ok=True, call_id=call_id, code="ok", data=data)

            if clean_action == "stage.list":
                prefix = "" if arg_map.get("prefix") is None else str(arg_map["prefix"])
                tree = desk_fs.list_desk_tree(self._staging_dir, prefix=prefix)
                entries = list(tree.get("entries") or [])
                sessions_dir = self._staging_dir / ".harness" / "sessions"
                if sessions_dir.is_dir() and not sessions_dir.is_symlink():
                    for child in sorted(sessions_dir.iterdir()):
                        if (
                            child.is_symlink()
                            or not child.is_file()
                            or not child.name.endswith(".jsonl")
                        ):
                            continue
                        rel = f".harness/sessions/{child.name}"
                        if prefix and not rel.startswith(prefix):
                            continue
                        st = os.lstat(child)
                        entries.append(
                            {
                                "path": rel,
                                "kind": "session",
                                "bytes": int(st.st_size),
                                "modified_at_ns": int(st.st_mtime_ns),
                            }
                        )
                entries.sort(key=lambda entry: str(entry["path"]))
                total_bytes = sum(int(e.get("bytes") or 0) for e in entries)
                return GatewayResponse(
                    ok=True,
                    call_id=call_id,
                    code="ok",
                    data={
                        "prefix": prefix,
                        "entries": entries,
                        "files": entries,
                        "total_files": len(entries),
                        "total_bytes": total_bytes,
                    },
                )

            if clean_action == "stage.delete":
                path = arg_map.get("path")
                if not isinstance(path, str) or not path.strip():
                    raise DomainRefused("stage.delete requires string path")
                data = desk_fs.delete_private_file(self._staging_dir, path)
                return GatewayResponse(ok=True, call_id=call_id, code="ok", data=data)

            return GatewayResponse(
                ok=False,
                call_id=call_id,
                code="policy_denied",
                error_message=(
                    f"Action '{clean_action}' is not permitted during Dreaming; "
                    "only stage.{read,write,list,delete} are available."
                ),
            )
        except AuthorizationRefused as exc:
            return GatewayResponse(
                ok=False, call_id=call_id, code="policy_denied", error_message=str(exc)
            )
        except ConflictRefused as exc:
            return GatewayResponse(
                ok=False, call_id=call_id, code="conflict", error_message=str(exc)
            )
        except (DomainRefused, ValueError, TypeError) as exc:
            return GatewayResponse(
                ok=False, call_id=call_id, code="invalid_args", error_message=str(exc)
            )


def _iter_mutable_memory_files(root: Path) -> list[tuple[str, Path]]:
    """Return sorted (relpath, Path) for MEMORY.md and memory/{topics,tasks,procedures}/*.md."""
    results: list[tuple[str, Path]] = []
    mem_md = root / "MEMORY.md"
    if mem_md.exists() and not mem_md.is_symlink() and mem_md.is_file():
        results.append(("MEMORY.md", mem_md))
    for sub in _MUTABLE_MEMORY_SUBDIRS:
        sub_dir = root / "memory" / sub
        if not sub_dir.is_dir() or sub_dir.is_symlink():
            continue
        for child in sorted(sub_dir.iterdir()):
            if (
                child.is_symlink()
                or not child.is_file()
                or not child.name.endswith(".md")
            ):
                continue
            try:
                desk_fs.validate_slug(child.name[:-3], "memory_slug")
            except DomainRefused:
                continue
            results.append((f"memory/{sub}/{child.name}", child))
    return results


def _iter_daily_episode_files(root: Path) -> list[tuple[str, Path]]:
    results: list[tuple[str, Path]] = []
    mem_dir = root / "memory"
    if not mem_dir.is_dir() or mem_dir.is_symlink():
        return results
    for child in sorted(mem_dir.iterdir()):
        if child.is_symlink() or not child.is_file():
            continue
        if desk_fs.DAILY_LOG_RE.fullmatch(child.name) is None:
            continue
        try:
            desk_fs.validate_daily_log_filename(child.name)
        except DomainRefused:
            continue
        results.append((f"memory/{child.name}", child))
    return results


def _capture_live_baseline_nolock(
    desk_root: Path,
) -> tuple[dict[str, str], int, dict[str, int]]:
    """Compute (baseline_hashes, pre_non_task_bytes, pre_daily_sizes) for company-scoped live Desk memory."""
    scoped_paths = frozenset(desk_fs.read_scope_manifest(desk_root).keys())
    hashes: dict[str, str] = {}
    non_task_bytes = 0
    for rel, path in _iter_mutable_memory_files(desk_root):
        if rel in scoped_paths:
            continue
        text = desk_fs.read_text_strict(desk_root, path, label=rel)
        raw = text.encode("utf-8")
        hashes[rel] = sha256(raw).hexdigest()
        if not rel.startswith("memory/tasks/"):
            non_task_bytes += len(raw)

    daily_sizes: dict[str, int] = {}
    for rel, path in _iter_daily_episode_files(desk_root):
        st = os.lstat(path)
        daily_sizes[rel] = int(st.st_size)

    return hashes, non_task_bytes, daily_sizes


def _extract_dream_scope_from_payload(
    payload: Mapping[str, Any] | None,
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Extract (allowed_session_keys, restricted_session_keys, restricted_resource_refs) from system:dream_due payload."""
    if not isinstance(payload, Mapping):
        return frozenset(), frozenset(), frozenset()
    inner = (
        payload.get("event_payload")
        if isinstance(payload.get("event_payload"), Mapping)
        else payload
    )
    raw_allowed = inner.get("allowed_session_thread_keys")
    raw_restricted_keys = inner.get("restricted_session_thread_keys")
    raw_restricted_refs = inner.get("restricted_resource_refs")
    allowed = (
        frozenset(
            str(k).strip() for k in raw_allowed if isinstance(k, str) and k.strip()
        )
        if isinstance(raw_allowed, (list, tuple, set, frozenset))
        else frozenset()
    )
    restricted_keys = (
        frozenset(
            str(k).strip()
            for k in raw_restricted_keys
            if isinstance(k, str) and k.strip()
        )
        if isinstance(raw_restricted_keys, (list, tuple, set, frozenset))
        else frozenset()
    )
    restricted_refs = (
        frozenset(
            str(r).strip()
            for r in raw_restricted_refs
            if isinstance(r, str) and r.strip()
        )
        if isinstance(raw_restricted_refs, (list, tuple, set, frozenset))
        else frozenset()
    )
    return allowed, restricted_keys, restricted_refs


def _prepare_staging_snapshot(
    desk_root: Path,
    staging_dir: Path,
    *,
    last_dream_at_ns: int,
    allowed_session_thread_keys: frozenset[str] = frozenset(),
    restricted_session_thread_keys: frozenset[str] = frozenset(),
    restricted_resource_refs: frozenset[str] = frozenset(),
) -> tuple[dict[str, str], int, dict[str, int], list[str], list[str]]:
    """Copy company-scoped live memory and audience-scoped recent sessions into isolated dream_staging."""
    root = desk_root.absolute()
    stage = desk_fs.ensure_private_dir(staging_dir, root_boundary=root)
    mem_stage = desk_fs.ensure_private_dir(stage / "memory", root_boundary=stage)
    for sub in _MUTABLE_MEMORY_SUBDIRS:
        desk_fs.ensure_private_dir(mem_stage / sub, root_boundary=stage)
    sessions_stage = desk_fs.ensure_private_dir(
        stage / ".harness" / "sessions", root_boundary=stage
    )

    recent_episodes: list[str] = []
    recent_sessions: list[str] = []
    mutable_snapshot: list[tuple[str, str]] = []
    daily_snapshot: list[tuple[str, str]] = []
    session_snapshot: list[tuple[str, str]] = []

    with desk_fs.desk_lock(root):
        _recover_incomplete_dream_commit_nolock(root)
        scoped_paths = frozenset(desk_fs.read_scope_manifest(root).keys())
        baseline_hashes, pre_non_task_bytes, pre_daily_sizes = (
            _capture_live_baseline_nolock(root)
        )
        for rel, path in _iter_mutable_memory_files(root):
            if rel in scoped_paths:
                continue
            text = desk_fs.read_text_strict(root, path, label=rel)
            mutable_snapshot.append((rel, text))

        for rel, path in _iter_daily_episode_files(root):
            st = os.lstat(path)
            raw_text = desk_fs.read_text_strict(root, path, label=rel)
            staged_text = desk_fs.redact_restricted_daily_episodes(
                raw_text,
                restricted_resource_refs=restricted_resource_refs,
                restricted_thread_keys=restricted_session_thread_keys,
            )
            daily_snapshot.append((rel, staged_text))
            pre_daily_sizes[rel] = len(staged_text.encode("utf-8"))
            if int(st.st_mtime_ns) >= last_dream_at_ns:
                recent_episodes.append(rel)

        live_sessions_dir = root / ".harness" / "sessions"
        if live_sessions_dir.is_dir() and not live_sessions_dir.is_symlink():
            session_candidates: list[tuple[int, str, Path]] = []
            for child in live_sessions_dir.iterdir():
                if (
                    child.is_symlink()
                    or not child.is_file()
                    or not child.name.endswith(".jsonl")
                ):
                    continue
                session_key = child.name[:-6]
                try:
                    desk_fs.validate_safe_name(session_key, "session_key")
                except DomainRefused:
                    continue
                # Fail-closed channel scope isolation: never stage members-only or unverified
                # channel sessions into company-wide Dream consolidation.
                if (
                    session_key.startswith("ch_")
                    and session_key not in allowed_session_thread_keys
                ):
                    continue
                try:
                    st = os.lstat(child)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                    continue
                mtime_ns = int(st.st_mtime_ns)
                if last_dream_at_ns > 0 and mtime_ns < last_dream_at_ns:
                    continue
                session_candidates.append((mtime_ns, child.name, child))

            # Select newest sessions first, bounded by file count and total bytes.
            session_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            staged_bytes = 0
            for _mtime_ns, fname, child in session_candidates:
                if len(session_snapshot) >= _MAX_STAGED_SESSIONS:
                    break
                try:
                    text = desk_fs.read_text_strict(
                        root, child, label=f".harness/sessions/{fname}"
                    )
                except DomainRefused:
                    continue
                encoded_len = len(text.encode("utf-8"))
                if (
                    session_snapshot
                    and staged_bytes + encoded_len > _MAX_STAGED_SESSIONS_BYTES
                ):
                    continue
                if encoded_len > _MAX_STAGED_SESSIONS_BYTES:
                    continue
                staged_bytes += encoded_len
                session_snapshot.append((fname, text))
                recent_sessions.append(f".harness/sessions/{fname}")

    # Materialize staging files outside desk_lock(root) so no two desk locks are ever nested.
    for rel, text in mutable_snapshot:
        desk_fs.write_text_atomic(stage, stage / rel, text)
    for rel, text in daily_snapshot:
        desk_fs.write_text_atomic(stage, stage / rel, text)
    for fname, text in session_snapshot:
        desk_fs.write_text_atomic(stage, sessions_stage / fname, text)

    recent_sessions.sort()
    return (
        baseline_hashes,
        pre_non_task_bytes,
        pre_daily_sizes,
        recent_episodes,
        recent_sessions,
    )


def validate_dream_staging(
    desk_root: Path,
    staging_dir: Path,
    *,
    baseline_hashes: Mapping[str, str],
    pre_non_task_bytes: int,
    pre_daily_sizes: Mapping[str, int],
    scrub_fn: Callable[[str], tuple[str, int]] | None = None,
) -> tuple[bool, str]:
    """Run all 6 Pre-Commit Validation Gate checks on dream_staging before atomic commit."""
    root = desk_root.absolute()
    stage = staging_dir.absolute()
    try:
        stage.relative_to(root)
        stage_lock_root = root
    except ValueError:
        stage_lock_root = stage

    # Check 1: MEMORY.md <= 200 lines and <= 24_576 UTF-8 bytes.
    staged_mem_md = stage / "MEMORY.md"
    if staged_mem_md.exists():
        if staged_mem_md.is_symlink() or not staged_mem_md.is_file():
            return False, "invalid_memory_md_type"
        try:
            mem_text = desk_fs.read_text_strict(
                stage_lock_root, staged_mem_md, label="MEMORY.md"
            )
        except DomainRefused:
            return False, "unreadable_memory_md"
        if (
            desk_fs.count_lines(mem_text) > desk_fs.MEMORY_MD_MAX_LINES
            or len(mem_text.encode("utf-8")) > desk_fs.MEMORY_MD_MAX_BYTES
        ):
            return False, "memory_md_cap_exceeded"

    # Check 2: Every file in dream_staging/memory/** <= 65_536 B, and combined post-commit curated
    # mutable files (effective staged company files + retained live members-scoped files) <= 256 & <= 4 MiB.
    # Append-only daily logs (memory/YYYY-MM-DD.md) are excluded from the 256-file curated cap.
    staged_files = desk_fs.iter_memory_files(stage)
    for rel, _path, st in staged_files:
        size = int(st.st_size)
        if rel != "MEMORY.md" and size > desk_fs.MEMORY_FILE_MAX_BYTES:
            return False, f"memory_file_size_exceeded:{rel}"
    with desk_fs.desk_lock(root):
        scoped_paths = frozenset(
            p
            for p in desk_fs.read_scope_manifest(root).keys()
            if not p.startswith(".harness/")
        )
        retained_scoped_files = [
            (rel, path, st)
            for rel, path, st in desk_fs.iter_mutable_memory_files(root)
            if rel in scoped_paths
        ]
    staged_mutable_files = desk_fs.iter_mutable_memory_files(stage)
    effective_staged_mutable = [
        (rel, path, st)
        for rel, path, st in staged_mutable_files
        if rel not in scoped_paths
    ]
    combined_mutable_count = len(effective_staged_mutable) + len(retained_scoped_files)
    if combined_mutable_count > desk_fs.MEMORY_MAX_FILES:
        return False, "memory_file_count_exceeded"
    combined_mutable_bytes = sum(
        int(st.st_size) for _rel, _path, st in effective_staged_mutable
    ) + sum(int(st.st_size) for _rel, _path, st in retained_scoped_files)
    if combined_mutable_bytes > desk_fs.MEMORY_TOTAL_MAX_BYTES:
        return False, "memory_total_bytes_exceeded"

    # Check 3: Invisible control char + secret pattern scan across curated memory files.
    post_non_task_bytes = 0
    for rel, path in _iter_mutable_memory_files(stage):
        try:
            raw_text = desk_fs.read_text_strict(stage_lock_root, path, label=rel)
        except DomainRefused:
            return False, f"unreadable_staged_file:{rel}"
        if desk_fs.strip_invisible_control_chars(raw_text) != raw_text:
            return False, f"invisible_control_chars:{rel}"
        _cleaned, secret_hits = desk_fs.scrub_secret_patterns_with_count(raw_text)
        if secret_hits > 0:
            return False, f"unredacted_secret:{rel}"
        if scrub_fn is not None:
            _scrubbed, extra_hits = scrub_fn(raw_text)
            if extra_hits > 0:
                return False, f"unredacted_secret:{rel}"
        if not rel.startswith("memory/tasks/"):
            post_non_task_bytes += len(raw_text.encode("utf-8"))

    # Check 4: Zero daily episodic memory/YYYY-MM-DD.md files deleted or shrunk.
    for rel, pre_size in pre_daily_sizes.items():
        daily_path = stage / rel
        if (
            not daily_path.exists()
            or daily_path.is_symlink()
            or not daily_path.is_file()
        ):
            return False, f"daily_log_deleted:{rel}"
        if int(os.lstat(daily_path).st_size) < int(pre_size):
            return False, f"daily_log_shrunk:{rel}"

    # Check 5: Baseline-Hash CAS Guard (concurrent live write conflict check).
    with desk_fs.desk_lock(root):
        live_hashes, _live_non_task, _live_daily = _capture_live_baseline_nolock(root)
    if dict(live_hashes) != dict(baseline_hashes):
        return False, "baseline_hash_conflict"

    # Check 6: 40% Net-Loss Shrinkage Guard on curated non-task memory.
    if pre_non_task_bytes >= _SHRINKAGE_MIN_PRE_BYTES:
        min_allowed = int(pre_non_task_bytes * _SHRINKAGE_MIN_RETENTION_RATIO)
        if post_non_task_bytes < min_allowed:
            return False, "net_loss_shrinkage_exceeded"

    return True, "ok"


def _create_version_backup_nolock(desk_root: Path, version_id: str) -> Path:
    """Snapshot curated mutable memory only (daily episodic logs are immutable and never copied)."""
    versions_root = desk_fs.ensure_private_dir(
        desk_root / ".harness" / "versions", root_boundary=desk_root
    )
    backup_dir = desk_fs.ensure_private_dir(
        versions_root / version_id, root_boundary=desk_root
    )
    mem_backup = desk_fs.ensure_private_dir(
        backup_dir / "memory", root_boundary=desk_root
    )
    for sub in _MUTABLE_MEMORY_SUBDIRS:
        desk_fs.ensure_private_dir(mem_backup / sub, root_boundary=desk_root)

    scoped_paths = frozenset(desk_fs.read_scope_manifest(desk_root).keys())
    for rel, path in _iter_mutable_memory_files(desk_root):
        if rel in scoped_paths:
            continue
        text = desk_fs.read_text_strict(desk_root, path, label=rel)
        # Re-enter desk_lock(desk_root) rather than nesting a distinct lock on backup_dir.
        desk_fs.write_text_atomic(desk_root, backup_dir / rel, text)
    return backup_dir


def _prune_version_snapshots_nolock(
    desk_root: Path, *, keep: int = _MAX_VERSION_SNAPSHOTS
) -> None:
    versions_root = desk_root / ".harness" / "versions"
    if not versions_root.is_dir() or versions_root.is_symlink():
        return
    dirs = sorted(
        (d for d in versions_root.iterdir() if d.is_dir() and not d.is_symlink()),
        key=lambda p: p.name,
    )
    excess = len(dirs) - max(1, int(keep))
    for old_dir in dirs[: max(0, excess)]:
        shutil.rmtree(old_dir, ignore_errors=True)


def _restore_version_snapshot_nolock(root: Path, version_id: str) -> list[str]:
    """Restore MEMORY.md and memory/{topics,tasks,procedures}/ from .harness/versions/<version_id>/."""
    clean_ver = desk_fs.validate_safe_name(version_id, "version_id")
    versions_root = root / ".harness" / "versions"
    target_ver_dir = desk_fs.resolve_contained_path(
        root, f".harness/versions/{clean_ver}"
    )
    if (
        not versions_root.is_dir()
        or versions_root.is_symlink()
        or not target_ver_dir.is_dir()
        or target_ver_dir.is_symlink()
    ):
        raise DomainRefused(f"Unknown Dream memory snapshot version: {clean_ver!r}")

    scoped_paths = frozenset(desk_fs.read_scope_manifest(root).keys())
    backup_files: dict[str, str] = {}
    for rel, path in _iter_mutable_memory_files(target_ver_dir):
        if rel in scoped_paths:
            continue
        backup_files[rel] = desk_fs.read_text_strict(root, path, label=rel)

    live_before = {rel for rel, _p in _iter_mutable_memory_files(root)}
    for rel, content in sorted(backup_files.items()):
        dest = desk_fs.resolve_contained_path(root, rel)
        desk_fs.ensure_private_dir(dest.parent, root_boundary=root)
        desk_fs.write_text_atomic(root, dest, content)

    # Remove mutable files created after the target snapshot (never touch daily logs or members-scoped notes).
    for rel in sorted(live_before):
        if rel == "MEMORY.md" or rel in backup_files or rel in scoped_paths:
            continue
        if any(rel.startswith(f"memory/{sub}/") for sub in _MUTABLE_MEMORY_SUBDIRS):
            dest = desk_fs.resolve_contained_path(root, rel)
            if dest.exists() and not dest.is_symlink() and dest.is_file():
                dest.unlink()

    if "MEMORY.md" not in backup_files:
        mem_path = root / "MEMORY.md"
        if mem_path.exists() and not mem_path.is_symlink() and mem_path.is_file():
            desk_fs.write_text_atomic(root, mem_path, "")

    return sorted(backup_files.keys())


def _pending_commit_marker_path(root: Path) -> Path:
    return root / ".harness" / "versions" / _PENDING_COMMIT_FILENAME


def _clear_pending_commit_marker_nolock(root: Path) -> None:
    marker = _pending_commit_marker_path(root)
    try:
        if marker.exists() and not marker.is_symlink():
            marker.unlink()
    except OSError:
        pass


def _recover_incomplete_dream_commit_nolock(root: Path) -> str | None:
    """Restore pre-commit backup if an interrupted multi-file Dream commit left a pending marker."""
    marker = _pending_commit_marker_path(root)
    if not marker.exists() or marker.is_symlink() or not marker.is_file():
        return None
    try:
        raw = desk_fs.read_text_strict(root, marker, label=_PENDING_COMMIT_FILENAME)
        parsed = json.loads(raw)
        version_id = (
            str(parsed.get("version_id") or "").strip()
            if isinstance(parsed, Mapping)
            else ""
        )
    except (DomainRefused, OSError, json.JSONDecodeError) as exc:
        log_scrubbed(
            _LOGGER,
            logging.WARNING,
            "dream_pending_commit_marker_unreadable",
            error=str(exc),
        )
        _clear_pending_commit_marker_nolock(root)
        return None

    if not version_id:
        _clear_pending_commit_marker_nolock(root)
        return None

    restored = _restore_version_snapshot_nolock(root, version_id)
    _clear_pending_commit_marker_nolock(root)
    log_scrubbed(
        _LOGGER,
        logging.WARNING,
        "dream_incomplete_commit_recovered",
        version_id=version_id,
        restored_files=len(restored),
    )
    return version_id


def recover_incomplete_dream_commit(desk_root: Path) -> str | None:
    """Fast-path startup/reopen recovery for interrupted multi-file Dream commits."""
    root = desk_root.absolute()
    if not _pending_commit_marker_path(root).exists():
        return None
    with desk_fs.desk_lock(root):
        return _recover_incomplete_dream_commit_nolock(root)


def _atomic_commit_staging(
    desk_root: Path,
    staging_dir: Path,
    *,
    run_id: str,
    baseline_hashes: Mapping[str, str],
    pre_non_task_bytes: int,
    pre_daily_sizes: Mapping[str, int],
    occurred_at_ns: int,
    scrub_fn: Callable[[str], tuple[str, int]] | None = None,
) -> tuple[bool, str, str | None]:
    """Validate staging under desk_lock, journal backup marker, and commit or roll back cleanly."""
    root = desk_root.absolute()
    stage = staging_dir.absolute()
    safe_run = desk_fs.validate_safe_name(run_id, "run_id")
    version_id = desk_fs.validate_safe_name(
        f"{occurred_at_ns}_{safe_run}"[:64], "version_id"
    )

    with desk_fs.desk_lock(root):
        _recover_incomplete_dream_commit_nolock(root)
        ok, reason = validate_dream_staging(
            root,
            stage,
            baseline_hashes=baseline_hashes,
            pre_non_task_bytes=pre_non_task_bytes,
            pre_daily_sizes=pre_daily_sizes,
            scrub_fn=scrub_fn,
        )
        if not ok:
            return False, reason, None

        _create_version_backup_nolock(root, version_id)
        marker_path = _pending_commit_marker_path(root)
        desk_fs.ensure_private_dir(marker_path.parent, root_boundary=root)
        desk_fs.write_text_atomic(
            root,
            marker_path,
            json.dumps(
                {
                    "version_id": version_id,
                    "run_id": safe_run,
                    "started_at_ns": int(occurred_at_ns),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n",
        )

        try:
            scoped_paths = frozenset(desk_fs.read_scope_manifest(root).keys())
            staged_mutable = {
                rel: desk_fs.read_text_strict(root, path, label=rel)
                for rel, path in _iter_mutable_memory_files(stage)
                if rel not in scoped_paths
            }
            for rel, content in sorted(staged_mutable.items()):
                target = desk_fs.resolve_contained_path(root, rel)
                desk_fs.ensure_private_dir(target.parent, root_boundary=root)
                desk_fs.write_text_atomic(root, target, content)

            # Remove mutable files deleted during Dreaming (never delete MEMORY.md, daily logs, or members-scoped notes).
            for rel in sorted(baseline_hashes):
                if rel == "MEMORY.md" or rel in staged_mutable or rel in scoped_paths:
                    continue
                if any(
                    rel.startswith(f"memory/{sub}/") for sub in _MUTABLE_MEMORY_SUBDIRS
                ):
                    target = desk_fs.resolve_contained_path(root, rel)
                    if target.exists() and not target.is_symlink() and target.is_file():
                        target.unlink()

            desk_fs.write_dream_state(
                root,
                {
                    "last_dream_at_ns": int(occurred_at_ns),
                    "completed_shifts_since_dream": 0,
                    "last_version_id": version_id,
                },
            )
            _clear_pending_commit_marker_nolock(root)
        except BaseException as exc:
            try:
                _restore_version_snapshot_nolock(root, version_id)
                _clear_pending_commit_marker_nolock(root)
            except Exception as rb_exc:  # noqa: BLE001
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "dream_commit_rollback_failed",
                    version_id=version_id,
                    error=str(rb_exc),
                )
            if isinstance(exc, Exception):
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "dream_commit_failed_rolled_back",
                    version_id=version_id,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                return False, f"commit_failed:{type(exc).__name__}", None
            raise

        _prune_version_snapshots_nolock(root, keep=_MAX_VERSION_SNAPSHOTS)
    return True, "committed", version_id


def _build_dream_prompts(
    *,
    last_dream_at_ns: int,
    recent_episodes: list[str],
    recent_sessions: list[str],
    today_iso: str,
) -> tuple[str, str]:
    system_prompt = "\n".join(
        [
            "You are running an isolated Priority Tier 4 Idle-Time Dream consolidation shift.",
            "Only staging tools (`stage.read`, `stage.write`, `stage.list`, `stage.delete` — or MCP-encoded `stage__read`, `stage__write`, `stage__list`, `stage__delete`) are available.",
            "You MUST NEVER write outside memory/ or MEMORY.md, and you MUST NEVER modify or delete daily memory/YYYY-MM-DD.md logs.",
            "",
            "Follow the 4-phase Dreaming protocol strictly:",
            "1. Orient: inspect `MEMORY.md` and existing `memory/{topics,tasks,procedures}/` files via `stage.list` / `stage.read`.",
            "2. Gather Signal: inspect recent daily `memory/YYYY-MM-DD.md` logs and `.harness/sessions/*.jsonl` transcripts for BOTH successes AND failures (contrastive signal).",
            "3. Consolidate & Prune:",
            f"   - Anchor all relative time words ('today', 'yesterday', 'next week') to explicit ISO-8601 dates using today={today_iso}.",
            "   - Reconcile factual contradictions against raw daily logs/sessions and merge duplicates.",
            "   - Delete completed one-off `memory/tasks/<slug>.md` files once confirmed finished.",
            "   - Distill contrastive lessons into `memory/procedures/<slug>.md` with mandatory headings: `## When to Use`, `## When NOT to Use`, and `## Procedure`.",
            "   - Keep `MEMORY.md` <= 200 lines and <= 24576 bytes by moving details into `memory/topics/<slug>.md`.",
            "4. Preserve History: NEVER delete historical lessons purely due to age, and ALWAYS preserve explicit Board directives unless superseded by verified episode evidence (demote into `memory/topics/` or mark `[DEPRECATED: <reason> (<ISO-date>)]` instead).",
            "5. Channel Scope Isolation: Only company-wide sessions and non-restricted shifts are staged. Never persist confidential or members-only channel details into global `MEMORY.md`.",
        ]
    )
    ep_list = ", ".join(f"`{p}`" for p in recent_episodes) or "(none)"
    sess_list = ", ".join(f"`{p}`" for p in recent_sessions) or "(none)"
    user_prompt = "\n".join(
        [
            f"Dream Consolidation Window: today={today_iso}, last_dream_at_ns={last_dream_at_ns}",
            f"- Recent daily episodes: {ep_list}",
            f"- Recent session transcripts: {sess_list}",
            "",
            "Consolidate staged operational memory using `stage.list`, `stage.read`, `stage.write`, and `stage.delete`, then summarize your updates concisely.",
        ]
    )
    return system_prompt, user_prompt


class DreamRunner:
    """Executes an isolated Tier 4 Dreaming shift against dream_staging with atomic swap."""

    def run_dream_shift(
        self,
        *,
        item: InboxItem,
        desk: DeskHandle,
        binding: RuntimeBinding,
        adapter_registry: AdapterRegistry,
        cancel_event: threading.Event,
        now_ns: int | None = None,
        scrub_fn: Callable[[str], tuple[str, int]] | None = None,
        preempt_check: Callable[[], bool] | None = None,
    ) -> RunOutcome:
        if cancel_event.is_set() or (preempt_check is not None and preempt_check()):
            cancel_event.set()
            return RunOutcome(
                status="interrupted",
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                cost_minor=0,
                error_code="dream_preempted"
                if (preempt_check is not None and preempt_check())
                else "dream_interrupted",
            )

        ts = now_ns if now_ns is not None else time_ns()
        today_iso = datetime.datetime.fromtimestamp(
            ts / 1_000_000_000.0, tz=datetime.timezone.utc
        ).strftime("%Y-%m-%d")
        desk_root = desk.desk_root.absolute()
        staging_dir = desk.scratch_dir.absolute() / "dream_staging"

        try:
            state = desk_fs.read_dream_state(desk_root)
            last_dream_at_ns = int(state.get("last_dream_at_ns") or 0)
            allowed_session_keys, restricted_session_keys, restricted_refs = (
                _extract_dream_scope_from_payload(item.payload)
            )
            (
                baseline_hashes,
                pre_non_task_bytes,
                pre_daily_sizes,
                recent_episodes,
                recent_sessions,
            ) = _prepare_staging_snapshot(
                desk_root,
                staging_dir,
                last_dream_at_ns=last_dream_at_ns,
                allowed_session_thread_keys=allowed_session_keys,
                restricted_session_thread_keys=restricted_session_keys,
                restricted_resource_refs=restricted_refs,
            )

            dream_binding = _resolve_dream_binding(
                binding,
                adapter_registry=adapter_registry,
                desk_root=desk_root,
            )
            actual_provider = _normalize_dream_provider(dream_binding.provider)
            try:
                adapter = adapter_registry.resolve(dream_binding.adapter)
            except DomainRefused as exc:
                return RunOutcome(
                    status="fatal_error",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                    error_code=str(exc),
                )

            staging_gw = _StagingGatewayClient(
                staging_dir,
                cancel_event=cancel_event,
                preempt_check=preempt_check,
            )
            capabilities = staging_gw.list_capabilities()
            dream_sys, dream_user = _build_dream_prompts(
                last_dream_at_ns=last_dream_at_ns,
                recent_episodes=recent_episodes,
                recent_sessions=recent_sessions,
                today_iso=today_iso,
            )

            turn = invoke_adapter_shift(
                adapter,
                ShiftRequest(
                    item=item,
                    gateway=staging_gw,
                    desk=desk,
                    binding=dream_binding,
                    system_prompt=dream_sys,
                    user_prompt=dream_user,
                    capabilities=capabilities,
                    cancel_event=cancel_event,
                    prior_messages=(),
                    stable_prefix=dream_sys,
                    dynamic_suffix=f"dream_run_id={item.run_id}",
                    stable_prefix_sha256=sha256(dream_sys.encode("utf-8")).hexdigest(),
                    resumed_uncompacted_turns=0,
                    latest_persisted_seq=0,
                ),
            )

            preempted = preempt_check is not None and preempt_check()
            if preempted:
                cancel_event.set()
            if cancel_event.is_set() or turn.status == "interrupted" or preempted:
                return RunOutcome(
                    status="interrupted",
                    input_tokens=max(0, int(turn.input_tokens)),
                    cached_input_tokens=max(0, int(turn.cached_input_tokens)),
                    output_tokens=max(0, int(turn.output_tokens)),
                    cost_minor=max(0, int(turn.cost_minor)),
                    currency=turn.currency,
                    error_code=(
                        "dream_preempted"
                        if preempted
                        else (turn.error_code or "dream_interrupted")
                    ),
                    tool_calls_made=max(0, int(turn.tool_calls_made)),
                    actual_model=dream_binding.model,
                    actual_provider=actual_provider,
                )

            if turn.status != "completed":
                return RunOutcome(
                    status=turn.status,
                    input_tokens=max(0, int(turn.input_tokens)),
                    cached_input_tokens=max(0, int(turn.cached_input_tokens)),
                    output_tokens=max(0, int(turn.output_tokens)),
                    cost_minor=max(0, int(turn.cost_minor)),
                    currency=turn.currency,
                    error_code=turn.error_code,
                    final_text=turn.final_text,
                    tool_calls_made=max(0, int(turn.tool_calls_made)),
                    actual_model=dream_binding.model,
                    actual_provider=actual_provider,
                )

            committed, reason, version_id = _atomic_commit_staging(
                desk_root,
                staging_dir,
                run_id=item.run_id,
                baseline_hashes=baseline_hashes,
                pre_non_task_bytes=pre_non_task_bytes,
                pre_daily_sizes=pre_daily_sizes,
                occurred_at_ns=ts,
                scrub_fn=scrub_fn,
            )
            if not committed:
                return RunOutcome(
                    status="fatal_error",
                    input_tokens=max(0, int(turn.input_tokens)),
                    cached_input_tokens=max(0, int(turn.cached_input_tokens)),
                    output_tokens=max(0, int(turn.output_tokens)),
                    cost_minor=max(0, int(turn.cost_minor)),
                    currency=turn.currency,
                    error_code=f"dream_validation_failed:{reason}",
                    final_text=turn.final_text,
                    tool_calls_made=max(0, int(turn.tool_calls_made)),
                    actual_model=dream_binding.model,
                    actual_provider=actual_provider,
                )

            return RunOutcome(
                status="completed",
                input_tokens=max(0, int(turn.input_tokens)),
                cached_input_tokens=max(0, int(turn.cached_input_tokens)),
                output_tokens=max(0, int(turn.output_tokens)),
                cost_minor=max(0, int(turn.cost_minor)),
                currency=turn.currency,
                final_text=turn.final_text
                or f"Dream consolidated (version {version_id})",
                tool_calls_made=max(0, int(turn.tool_calls_made)),
                actual_model=dream_binding.model,
                actual_provider=actual_provider,
            )
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)


def desk_rollback_memory(
    desk_root: Path,
    version_id: str,
    *,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Atomically restore MEMORY.md and memory/{topics,tasks,procedures}/ from .harness/versions/<version_id>/."""
    clean_ver = desk_fs.validate_safe_name(version_id, "version_id")
    root = desk_root.absolute()
    ts = now_ns if now_ns is not None else time_ns()
    pre_id = desk_fs.validate_safe_name(f"{ts}_pre_rollback"[:64], "version_id")

    with desk_fs.desk_lock(root):
        _recover_incomplete_dream_commit_nolock(root)
        versions_root = root / ".harness" / "versions"
        target_ver_dir = desk_fs.resolve_contained_path(
            root, f".harness/versions/{clean_ver}"
        )
        if (
            not versions_root.is_dir()
            or versions_root.is_symlink()
            or not target_ver_dir.is_dir()
            or target_ver_dir.is_symlink()
        ):
            raise DomainRefused(f"Unknown Dream memory snapshot version: {clean_ver!r}")

        _create_version_backup_nolock(root, pre_id)
        desk_fs.write_text_atomic(
            root,
            _pending_commit_marker_path(root),
            json.dumps(
                {
                    "version_id": pre_id,
                    "operation": "rollback",
                    "target_version_id": clean_ver,
                    "started_at_ns": int(ts),
                },
                sort_keys=True,
            ),
        )
        try:
            restored = _restore_version_snapshot_nolock(root, clean_ver)
            state = desk_fs.read_dream_state(root)
            state["last_version_id"] = clean_ver
            desk_fs.write_dream_state(root, state)
            _clear_pending_commit_marker_nolock(root)
        except BaseException:
            try:
                _restore_version_snapshot_nolock(root, pre_id)
                _clear_pending_commit_marker_nolock(root)
            except Exception as rb_exc:  # noqa: BLE001
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "dream_rollback_recovery_failed",
                    version_id=pre_id,
                    error=str(rb_exc),
                )
            raise

        _prune_version_snapshots_nolock(root, keep=_MAX_VERSION_SNAPSHOTS)

    return {
        "version_id": clean_ver,
        "pre_rollback_version_id": pre_id,
        "restored_files": restored,
    }


__all__ = [
    "DreamRunner",
    "_StagingGatewayClient",
    "desk_rollback_memory",
    "recover_incomplete_dream_commit",
    "validate_dream_staging",
]
