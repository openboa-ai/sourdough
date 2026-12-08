"""Plane 1 unforgeable verification merge gate helper for PublishCoordinator (REQ-CW3-02)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.foundation.checks_config import CHECKS_MANIFEST_FILE, parse_checks_manifest
from sourdough.foundation.contracts.repos import (
    BranchVerificationReport,
    BranchVerifier,
    RepoStore,
)
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import WorkEntryRecord
from sourdough.foundation.errors import NotFoundError, PreconditionFailedError


@dataclass(frozen=True, slots=True)
class VerificationGateContext:
    """Inputs required to evaluate and record Plane 1 branch verification before merge."""

    state: StateStore
    repo: RepoStore
    default_branch: str
    branch: str
    work_id: str | None
    changed_files: Sequence[str]
    now_ns: int
    branch_verifier: BranchVerifier | None
    head_sha: str | None = None


def _has_authoritative_verification(
    state: StateStore, *, work_id: str | None, commit_sha: str, manifest_sha256: str
) -> bool:
    if not work_id:
        return False
    with state.begin_read() as ro:
        entries = ro.collab.list_work_entries(work_id, kind="verification", limit=50)
    for entry in reversed(entries):
        if entry.author_id != "system":
            continue
        try:
            meta = json.loads(entry.meta_json or "{}")
        except json.JSONDecodeError:
            continue
        if (
            isinstance(meta, dict)
            and meta.get("verified_by") == "plane1"
            and meta.get("commit_sha") == commit_sha
            and meta.get("checks_manifest_sha256") == manifest_sha256
            and meta.get("passed") is True
        ):
            return True
    return False


def _record_system_verification_entry(
    state: StateStore,
    *,
    work_id: str | None,
    report: BranchVerificationReport,
    manifest_sha256: str,
    now_ns: int,
) -> None:
    if not work_id:
        return
    meta = {
        "verified_by": "plane1",
        "branch": report.branch,
        "commit_sha": report.commit_sha,
        "checks_manifest_sha256": manifest_sha256,
        "passed": report.passed,
        "checks": [
            {
                "name": c.name,
                "passed": c.passed,
                "exit_code": c.exit_code,
                "timed_out": c.timed_out,
                "duration_ms": c.duration_ms,
                "output_tail": c.output_tail[:400],
            }
            for c in report.checks
        ],
    }
    status_word = "PASSED" if report.passed else "FAILED"
    body = (
        f"Plane 1 branch verification {status_word} for `{report.branch}` "
        f"@ `{report.commit_sha[:12]}`: {report.summary}"
    )
    with state.begin_write() as uow:
        if uow.collab.get_work_item(work_id) is not None:
            uow.collab.add_work_entry(
                WorkEntryRecord(
                    entry_id=0,
                    work_id=work_id,
                    author_id="system",
                    kind="verification",
                    body=body,
                    links_json=json.dumps([report.branch, f"commit:{report.commit_sha}"]),
                    meta_json=json.dumps(meta, sort_keys=True),
                    created_at_ns=now_ns,
                )
            )
            uow.commit()


async def enforce_plane1_verification_gate(ctx: VerificationGateContext) -> str | None:
    """Enforce default_branch:.sourdough/checks.json require_verification_for_merge fail-closed."""
    try:
        raw_checks = ctx.repo.read_file(CHECKS_MANIFEST_FILE, ref=ctx.default_branch)
    except NotFoundError:
        return None
    manifest = parse_checks_manifest(raw_checks)
    if not manifest.require_verification_for_merge:
        return None
    head_sha = (ctx.head_sha or "").strip()
    if not head_sha:
        commits = ctx.repo.log(ref=ctx.branch, limit=1)
        if not commits or not commits[0].sha:
            raise PreconditionFailedError(
                f"Cannot verify branch '{ctx.branch}': failed to resolve branch head commit SHA."
            )
        head_sha = commits[0].sha
    manifest_sha256 = hashlib.sha256(raw_checks).hexdigest()
    if _has_authoritative_verification(
        ctx.state, work_id=ctx.work_id, commit_sha=head_sha, manifest_sha256=manifest_sha256
    ):
        return head_sha
    if ctx.branch_verifier is None:
        raise PreconditionFailedError(
            "Merge blocked: default_branch:.sourdough/checks.json sets "
            "require_verification_for_merge=true, but no Plane 1 branch verifier is configured.",
            hint="Configure SandboxRuntime verification or disable require_verification_for_merge.",
        )
    report = await asyncio.to_thread(
        ctx.branch_verifier.verify_branch,
        branch=ctx.branch,
        commit_sha=head_sha,
        checks_manifest_raw=raw_checks,
        changed_files=tuple(ctx.changed_files),
    )
    _record_system_verification_entry(
        ctx.state,
        work_id=ctx.work_id,
        report=report,
        manifest_sha256=manifest_sha256,
        now_ns=ctx.now_ns,
    )
    if not report.passed:
        raise PreconditionFailedError(
            f"Plane 1 verification failed for '{ctx.branch}' @ {head_sha[:12]}: {report.summary}",
            hint="Fix failing checks on the feature branch, push, and retry merge.",
        )
    return head_sha


__all__ = ["VerificationGateContext", "enforce_plane1_verification_gate"]
