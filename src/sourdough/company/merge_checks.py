"""Pinned-`main` standing-check loader, diff-gate evaluator, and merge-receipt helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Final

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.company.task_attestations import (
    TaskRecord,
    find_latest_distinct_peer_attestation,
)
from sourdough.foundation.errors import NotFoundError, ServiceUnavailableError, ValidationError
from sourdough.foundation.types import AgentPolicy, CompanyPolicy, JsonValue, MergeReceipt
from sourdough.security.policy import classify_workspace_path, validate_skill_markdown

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.foundation.ports import BlobStore, GitDiffResult, GitProvider
    from sourdough.foundation.types import ArtifactRef
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle
    from sourdough.security.proposals import ProposalRecord

_JSON_OBJECT_ADAPTER: Final[TypeAdapter[dict[str, JsonValue]]] = TypeAdapter(dict[str, JsonValue])


@dataclass(frozen=True, slots=True)
class MergeGateOutcome:
    """Structured result from `MergeGateService.run_task_complete`."""

    status: (
        str  # merged | zero_diff | gated_proposal | merge_conflict | check_failed | review_required
    )
    commit_sha: str | None = None
    proposal_id: str | None = None
    receipt: MergeReceipt | None = None
    details: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class StandingCheck:
    """One pinned-`main` verification command defined in `.sourdough/checks.json`."""

    name: str
    argv: tuple[str, ...]
    cwd: str
    timeout_seconds: int
    path_globs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DiffGateResult:
    """Policy classification of a candidate task branch three-dot diff."""

    denied_paths: tuple[str, ...]
    skill_errors: tuple[str, ...]
    needs_owner_proposal: bool
    needs_peer_review: bool
    peer_review_paths: tuple[str, ...]
    peer_attestation: dict[str, object] | None


def resolve_learning_watermark(
    *,
    spec: Mapping[str, object],
    lctx: Mapping[str, object],
) -> str | None:
    """Advance trigger watermark strictly through actually harvested records without skipping."""
    existing_wm = str(spec["watermark_at"]) if spec.get("watermark_at") else None
    window_end = str(lctx["window_end_at"]) if lctx.get("window_end_at") else None
    harvested = str(lctx["harvested_watermark_at"]) if lctx.get("harvested_watermark_at") else None
    if harvested is not None:
        candidate = min(harvested, window_end) if window_end is not None else harvested
        return candidate if (existing_wm is None or candidate > existing_wm) else existing_wm
    if lctx.get("harvest_complete") is True and window_end is not None:
        return window_end if (existing_wm is None or window_end > existing_wm) else existing_wm
    return existing_wm


def find_merge_commit_complete(
    git: GitProvider,
    company_id: str,
    merge_id: str,
    since_commit_sha: str | None,
) -> str | None:
    """Paginate `GitProvider.find_merge_commit` until found or `scan_complete == True`."""
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while True:
        scan = git.find_merge_commit(
            company_id,
            merge_id,
            since_commit_sha,
            page_limit=200,
            cursor=cursor,
        )
        if scan.commit_sha is not None:
            return scan.commit_sha
        if scan.scan_complete:
            return None
        if scan.next_cursor is None or scan.next_cursor in seen_cursors:
            raise ServiceUnavailableError(
                "merge_scan_incomplete",
                "GitProvider.find_merge_commit did not complete and provided no valid cursor.",
            )
        seen_cursors.add(scan.next_cursor)
        cursor = scan.next_cursor


_ALLOWED_MANIFEST_KEYS: Final[frozenset[str]] = frozenset({"version", "checks"})
_ALLOWED_CHECK_KEYS: Final[frozenset[str]] = frozenset(
    {"name", "argv", "cwd", "timeout_seconds", "path_globs"}
)


def _parse_standing_check(item: object) -> StandingCheck:
    if not isinstance(item, dict):
        raise ValidationError("invalid_checks_manifest", "Each check entry must be a JSON object.")
    unknown_keys = sorted(str(k) for k in item if k not in _ALLOWED_CHECK_KEYS)
    if unknown_keys:
        raise ValidationError(
            "invalid_checks_manifest",
            f"Unknown standing check field(s): {', '.join(unknown_keys)}.",
        )
    argv_raw = item.get("argv")
    if (
        not isinstance(argv_raw, list)
        or not argv_raw
        or not all(isinstance(a, str) and a for a in argv_raw)
    ):
        raise ValidationError(
            "invalid_checks_manifest", "Each standing check requires a non-empty string argv list."
        )
    globs_raw = item.get("path_globs")
    if globs_raw is None:
        globs: tuple[str, ...] = ()
    elif isinstance(globs_raw, list) and all(isinstance(g, str) for g in globs_raw):
        globs = tuple(globs_raw)
    else:
        raise ValidationError("invalid_checks_manifest", "check.path_globs must be a string list.")
    raw_timeout = item.get("timeout_seconds", 120)
    if not isinstance(raw_timeout, int) or isinstance(raw_timeout, bool) or raw_timeout < 1:
        raise ValidationError(
            "invalid_checks_manifest", "check.timeout_seconds must be a positive integer."
        )
    raw_name = item.get("name", "check")
    raw_cwd = item.get("cwd", "/workspace")
    if not isinstance(raw_name, str) or not isinstance(raw_cwd, str):
        raise ValidationError(
            "invalid_checks_manifest", "check.name and check.cwd must be strings."
        )
    return StandingCheck(
        name=raw_name,
        argv=tuple(argv_raw),
        cwd=raw_cwd,
        timeout_seconds=raw_timeout,
        path_globs=globs,
    )


def load_pinned_main_checks(
    git: GitProvider,
    company_id: str,
    *,
    pinned_main_sha: str,
) -> tuple[StandingCheck, ...]:
    """Read `.sourdough/checks.json` strictly from `pinned_main_sha` (fail closed if malformed)."""
    if not pinned_main_sha.strip():
        raise ValidationError("invalid_pinned_main_sha", "pinned_main_sha must be non-empty.")
    try:
        raw = git.read_file(company_id, pinned_main_sha, ".sourdough/checks.json").decode("utf-8")
    except NotFoundError as exc:
        if exc.code == "workspace_file_not_found":
            return ()
        raise
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "invalid_checks_manifest", ".sourdough/checks.json is not valid UTF-8."
        ) from exc
    try:
        parsed = _JSON_OBJECT_ADAPTER.validate_json(raw)
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_checks_manifest", ".sourdough/checks.json must be a valid JSON object."
        ) from exc
    unknown_top = sorted(k for k in parsed if k not in _ALLOWED_MANIFEST_KEYS)
    if unknown_top:
        raise ValidationError(
            "invalid_checks_manifest",
            f"Unknown checks manifest field(s): {', '.join(unknown_top)}.",
        )
    if "checks" not in parsed or not isinstance(parsed["checks"], list):
        raise ValidationError(
            "invalid_checks_manifest",
            ".sourdough/checks.json must declare a 'checks' list (use [] if empty).",
        )
    return tuple(_parse_standing_check(item) for item in parsed["checks"])


@lru_cache(maxsize=512)
def _compile_path_glob(glob_pattern: str) -> re.Pattern[str]:
    norm_g = glob_pattern.lstrip("/")
    out: list[str] = ["^"]
    idx = 0
    length = len(norm_g)
    while idx < length:
        if norm_g[idx : idx + 3] == "**/":
            out.append("(?:.+/)?")
            idx += 3
        elif norm_g[idx : idx + 3] == "/**" and idx + 3 == length:
            out.append("(?:/.*)?")
            idx += 3
        elif norm_g[idx : idx + 2] == "**":
            out.append(".*")
            idx += 2
        elif norm_g[idx] == "*":
            out.append("[^/]*")
            idx += 1
        elif norm_g[idx] == "?":
            out.append("[^/]")
            idx += 1
        else:
            out.append(re.escape(norm_g[idx]))
            idx += 1
    out.append(r"\Z")
    return re.compile("".join(out))


def _glob_matches_path(path: str, glob_pattern: str) -> bool:
    norm_p = path.lstrip("/")
    norm_g = glob_pattern.lstrip("/")
    if norm_g in {"*", "**"}:
        return True
    return _compile_path_glob(norm_g).match(norm_p) is not None


def check_matches_paths(check: StandingCheck, paths: Sequence[str]) -> bool:
    """Return True when `check` applies to at least one changed path (or has empty globs)."""
    if not check.path_globs:
        return True
    return any(_glob_matches_path(p, g) for p in paths for g in check.path_globs)


def evaluate_diff_gates_with_handle(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    company_id: str,
    git: GitProvider,
    task: TaskRecord,
    agent_slug: str,
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    diff: GitDiffResult,
    candidate_ref: str | None = None,
) -> DiffGateResult:
    """Evaluate path gates, skill markdown validity, and active distinct peer attestations."""
    denied: list[str] = []
    owner_gated: list[str] = []
    peer_paths: list[str] = []
    skill_errors: list[str] = []
    read_ref = candidate_ref or task.git_branch

    for entry in diff.entries:
        gate = classify_workspace_path(
            normalized_path=entry.path,
            acting_agent_slug=agent_slug,
            company_policy=company_policy,
            agent_policy=agent_policy,
            is_delete=(entry.status == "deleted"),
        )
        if gate == "hard_denied":
            denied.append(entry.path)
        elif gate == "owner_proposal":
            owner_gated.append(entry.path)
        elif gate == "peer_review":
            peer_paths.append(entry.path)
        if (
            entry.status != "deleted"
            and entry.path.startswith("skills/")
            and entry.path.endswith("/SKILL.md")
        ):
            try:
                raw = git.read_file(company_id, read_ref, entry.path)
                validate_skill_markdown(entry.path, raw)
            except ValidationError as exc:
                skill_errors.append(exc.message)

    row = handle.fetchone("SELECT COUNT(*) AS c FROM agents WHERE status = 'active';")
    active_agents = int(row["c"] or 0) if row is not None else 0
    attest = find_latest_distinct_peer_attestation(
        handle,
        target_task_id=task.task_id,
        owner_agent_id=task.owner_agent_id,
        diff_digest_sha256=diff.diff_digest_sha256,
    )

    # Single-agent fallback: peer_review paths escalate to owner Proposal if < 2 active agents.
    # For mixed diffs with >= 2 active agents, BOTH owner Proposal AND peer review remain required!
    needs_owner = bool(owner_gated) or (bool(peer_paths) and active_agents < 2)
    needs_peer = bool(peer_paths) and active_agents >= 2
    return DiffGateResult(
        denied_paths=tuple(denied),
        skill_errors=tuple(skill_errors),
        needs_owner_proposal=needs_owner,
        needs_peer_review=needs_peer,
        peer_review_paths=tuple(peer_paths),
        peer_attestation=attest,
    )


def validate_artifact_refs(
    refs: Sequence[ArtifactRef],
    *,
    company_id: str,
    git: GitProvider,
    blob_store: BlobStore | None,
    commit_sha: str,
    candidate_sha: str | None = None,
) -> tuple[str, ...]:
    """Check declared outputs outside the write lock and return paths to guard during CAS."""
    paths: dict[str, None] = {}
    blobs: set[str] = set()
    for ref in refs:
        try:
            if ref.path is not None and ref.path not in paths:
                data = git.read_file(company_id, commit_sha, ref.path)
                if (
                    candidate_sha is not None
                    and candidate_sha != commit_sha
                    and (git.read_file(company_id, candidate_sha, ref.path) != data)
                ):
                    raise ValidationError(
                        "invalid_artifact_ref",
                        f"Zero-diff artifact '{ref.path}' differs from the pinned task base.",
                    )
                paths[ref.path] = None
            elif ref.blob_id is not None and ref.blob_id not in blobs:
                _verify_artifact_blob(blob_store, company_id, ref.blob_id)
                blobs.add(ref.blob_id)
        except NotFoundError as exc:
            raise ValidationError(
                "invalid_artifact_ref",
                f"Declared artifact '{ref.path or ref.blob_id}' was not found.",
            ) from exc
    return tuple(paths)


def _verify_artifact_blob(store: BlobStore | None, company_id: str, blob_id: str) -> None:
    if store is None:
        raise ValidationError("invalid_artifact_ref", "Company artifact storage is unavailable.")
    stream, meta = store.open_verified_stream(company_id, blob_id)
    # The port verifies the checksum before returning. Start the iterator so closing it
    # also releases the backing file without reading a second full copy of the blob.
    try:
        next(stream, None)
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()
    if meta.tier != "artifacts":
        raise ValidationError(
            "invalid_artifact_ref", f"Blob '{blob_id}' is temporary. Export a durable artifact."
        )


def load_approved_merge_receipt(prop: ProposalRecord, task: TaskRecord) -> MergeReceipt:
    """Carry forward approved `MergeReceipt` evidence (`coverage_complete=False` if absent)."""
    try:
        action = _JSON_OBJECT_ADAPTER.validate_json(prop.proposed_action_json)
    except PydanticValidationError:
        action = {}
    if "merge_receipt" in action and action["merge_receipt"] is not None:
        if not isinstance(action["merge_receipt"], dict):
            raise ValidationError(
                "invalid_merge_receipt",
                "Proposal proposed_action_json.merge_receipt must be an object.",
            )
        return MergeReceipt.model_validate(action["merge_receipt"])
    if task.merge_receipt_json:
        return MergeReceipt.model_validate_json(task.merge_receipt_json)
    raw_digest = action.get("diff_digest_sha256")
    diff_digest = raw_digest if isinstance(raw_digest, str) else None
    return MergeReceipt(
        checks_executed=0,
        checks_passed=0,
        diff_digest_sha256=diff_digest,
        coverage_complete=False,
    )


def paths_overlap_or_touch_checks(
    intervening_paths: Sequence[str],
    candidate_paths: Sequence[str],
    watched_globs: Sequence[str],
    *,
    has_global_checks: bool = False,
) -> bool:
    """Return True if intervening `main` edits invalidate candidate diff or executed checks."""
    if has_global_checks and bool(intervening_paths):
        return True
    cand_set = {p.lstrip("/") for p in candidate_paths}
    for raw_p in intervening_paths:
        p = raw_p.lstrip("/")
        if p == ".sourdough" or p.startswith(".sourdough/") or p in cand_set:
            return True
        if any(_glob_matches_path(p, g) for g in watched_globs):
            return True
    return False
