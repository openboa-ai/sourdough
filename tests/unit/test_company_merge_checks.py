"""Unit tests for pinned-`main` standing checks, diff-gate evaluation, & overlap detection."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.company.merge_checks import (
    StandingCheck,
    check_matches_paths,
    evaluate_diff_gates_with_handle,
    find_merge_commit_complete,
    load_approved_merge_receipt,
    load_pinned_main_checks,
    paths_overlap_or_touch_checks,
    resolve_learning_watermark,
)
from sourdough.company.task_attestations import get_task
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.errors import ServiceUnavailableError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import FileChange, MergeCommitScan
from sourdough.foundation.types import AgentPolicy, CompanyPolicy, ReviewPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.security.proposals import ProposalRecord

if TYPE_CHECKING:
    import pathlib


def test_pinned_checks_fail_closed_globs_overlap_and_learning_watermark(
    tmp_path: pathlib.Path,
) -> None:
    """Verify `.sourdough/checks.json` fails closed on corruption, globs match, & watermark safe."""
    git = DulwichGitProvider(tmp_path / "git")
    cid = new_id("company")
    sha0 = git.init_company_repo(cid)
    assert sha0 is not None
    assert load_pinned_main_checks(git, cid, pinned_main_sha=sha0) == ()

    # Valid manifest on main loads strictly from pinned SHA even after later commits!
    sha1 = git.commit_tree(
        cid,
        "main",
        sha0,
        (
            FileChange(
                path=".sourdough/checks.json",
                content=b'{"checks":[{"name":"unit","argv":["pytest"],"path_globs":["src/**/*.py"]}]}',
            ),
        ),
        author_name="Owner",
        author_email="o@local",
        message="add checks",
    )
    checks = load_pinned_main_checks(git, cid, pinned_main_sha=sha1)
    assert len(checks) == 1
    assert checks[0].name == "unit"
    # Recursive glob src/**/*.py matches BOTH 0 and multiple intermediate directories!
    assert check_matches_paths(checks[0], ["src/app.py"]) is True
    assert check_matches_paths(checks[0], ["src/a/b/app.py"]) is True
    assert check_matches_paths(checks[0], ["docs/readme.md"]) is False
    assert (
        check_matches_paths(
            StandingCheck(
                name="py",
                argv=("pytest",),
                cwd="/workspace",
                timeout_seconds=30,
                path_globs=("**/*.py",),
            ),
            ["a/b/c.py"],
        )
        is True
    )

    # Corrupted, null-checks, or missing-key manifests fail closed, while pinned sha1 still loads!
    sha2 = git.commit_tree(
        cid,
        "main",
        sha1,
        (FileChange(path=".sourdough/checks.json", content=b'{"checks": null}'),),
        author_name="Owner",
        author_email="o@local",
        message="null checks",
    )
    with pytest.raises(ValidationError) as null_err:
        load_pinned_main_checks(git, cid, pinned_main_sha=sha2)
    assert null_err.value.code == "invalid_checks_manifest"
    # Reading pinned sha1 still returns the pinned check list cleanly!
    assert len(load_pinned_main_checks(git, cid, pinned_main_sha=sha1)) == 1

    sha3 = git.commit_tree(
        cid,
        "main",
        sha2,
        (FileChange(path=".sourdough/checks.json", content=b'{"check": []}'),),
        author_name="Owner",
        author_email="o@local",
        message="misspelled checks key",
    )
    with pytest.raises(ValidationError) as bad_key_err:
        load_pinned_main_checks(git, cid, pinned_main_sha=sha3)
    assert bad_key_err.value.code == "invalid_checks_manifest"

    # Disjoint fast-path overlap detection catches .sourdough/, recursive globs, & global checks.
    assert paths_overlap_or_touch_checks([".sourdough/checks.json"], ["src/a.py"], []) is True
    assert paths_overlap_or_touch_checks(["src/b.py"], ["src/a.py"], ["src/**/*.py"]) is True
    assert paths_overlap_or_touch_checks(["docs/note.md"], ["src/a.py"], ["src/**/*.py"]) is False
    assert (
        paths_overlap_or_touch_checks(["docs/note.md"], ["src/a.py"], [], has_global_checks=True)
        is True
    )

    # Incomplete find_merge_commit scan without continuation cursor MUST fail closed!
    class _BrokenScanGit:
        def find_merge_commit(self, *_args: object, **_kwargs: object) -> MergeCommitScan:
            return MergeCommitScan(commit_sha=None, scan_complete=False, next_cursor=None)

    with pytest.raises(ServiceUnavailableError) as scan_err:
        find_merge_commit_complete(_BrokenScanGit(), cid, "tsk_1", sha0)  # type: ignore[arg-type]
    assert scan_err.value.code == "merge_scan_incomplete"

    # Learning watermark never skips unharvested records when harvest_complete is False.
    assert (
        resolve_learning_watermark(
            spec={"watermark_at": "2026-12-01T00:00:00Z"},
            lctx={"window_end_at": "2026-12-02T00:00:00Z", "harvest_complete": False},
        )
        == "2026-12-01T00:00:00Z"
    )
    assert (
        resolve_learning_watermark(
            spec={"watermark_at": "2026-12-01T00:00:00Z"},
            lctx={
                "window_end_at": "2026-12-02T00:00:00Z",
                "harvested_watermark_at": "2026-12-01T12:00:00Z",
            },
        )
        == "2026-12-01T12:00:00Z"
    )


def test_diff_gate_evaluates_single_agent_peer_escalation_and_protected_paths(
    tmp_path: pathlib.Path,
) -> None:
    """Verify single-agent company escalates peer_review paths to owner Proposal cleanly."""
    cid = new_id("company")
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    now_iso = format_utc(clock.now_utc())
    db = CompanyDatabase(tmp_path / "companies" / cid)
    git = DulwichGitProvider(tmp_path / "git")
    try:
        main0 = git.init_company_repo(cid)
        assert main0 is not None
        git.create_branch(cid, "task/t1", main0)
        git.commit_tree(
            cid,
            "task/t1",
            main0,
            (FileChange(path="src/critical.py", content=b"x = 1\n"),),
            author_name="Ops",
            author_email="ops@local",
            message="edit critical",
        )
        diff = git.diff(cid, "main", "task/t1")
        policy = CompanyPolicy(
            review_policy=ReviewPolicy(require_non_author_review_paths=("src/**",))
        )
        with db.write_tx() as tx:
            insert_company_bootstrap(
                tx,
                company_id=cid,
                slug="acme",
                name="Acme",
                policy=policy,
                node_public_key_ed25519="node-pub",
                owner_recovery_key_sha256=sha256_hex("rec-pub"),
                owner_display_name="Founder",
                owner_device_name="Laptop",
                owner_device_kind="browser",
                owner_public_key_ed25519="owner-pub",
                relay_url=None,
                clock=clock,
            )
            a1 = new_id("agent")
            t1 = new_id("task")
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, "
                "model_preference, policy_json, version, created_at, updated_at) "
                "VALUES (?, 'ops', 'Ops', '', 'active', 'm1', '{}', 1, ?, ?);",
                (a1, now_iso, now_iso),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, title, description, status, priority_lane, "
                "owner_agent_id, git_branch, base_commit_sha, version, created_at, updated_at) "
                "VALUES (?, 'T', '', 'running', 2, ?, 'task/t1', ?, 1, ?, ?);",
                (t1, a1, main0, now_iso, now_iso),
            )
            task = get_task(tx, t1)
            # Only 1 active agent -> peer_review path MUST escalate to owner Proposal!
            res_single = evaluate_diff_gates_with_handle(
                tx,
                company_id=cid,
                git=git,
                task=task,
                agent_slug="ops",
                company_policy=policy,
                agent_policy=AgentPolicy(),
                diff=diff,
            )
            assert res_single.needs_owner_proposal is True
            assert res_single.needs_peer_review is False

            # Add second active agent -> now requires distinct peer review!
            tx.execute(
                "INSERT INTO agents (agent_id, slug, name, role_summary, status, "
                "model_preference, policy_json, version, created_at, updated_at) "
                "VALUES (?, 'rev', 'Reviewer', '', 'active', 'm1', '{}', 1, ?, ?);",
                (new_id("agent"), now_iso, now_iso),
            )
            res_peer = evaluate_diff_gates_with_handle(
                tx,
                company_id=cid,
                git=git,
                task=task,
                agent_slug="ops",
                company_policy=policy,
                agent_policy=AgentPolicy(),
                diff=diff,
            )
            assert res_peer.needs_owner_proposal is False
            assert res_peer.needs_peer_review is True

            # Mixed diff (COMPANY.md + src/critical.py) with >= 2 agents requires BOTH gates!
            head1 = git.head_sha(cid, "task/t1")
            assert head1 is not None
            git.commit_tree(
                cid,
                "task/t1",
                head1,
                (FileChange(path="COMPANY.md", content=b"# Updated Charter\n"),),
                author_name="Ops",
                author_email="ops@local",
                message="edit charter too",
            )
            mixed_diff = git.diff(cid, "main", "task/t1")
            res_mixed = evaluate_diff_gates_with_handle(
                tx,
                company_id=cid,
                git=git,
                task=task,
                agent_slug="ops",
                company_policy=policy,
                agent_policy=AgentPolicy(),
                diff=mixed_diff,
            )
            assert res_mixed.needs_owner_proposal is True
            assert res_mixed.needs_peer_review is True

            # Missing merge receipt in proposal/task MUST report coverage_complete=False!
            empty_prop = ProposalRecord(
                proposal_id="prp_empty",
                task_id=t1,
                session_id="ses_empty",
                stop_kind="authority_expansion",
                action_kind="gated_merge",
                required_role="owner",
                summary="Merge",
                proposed_action_json="{}",
                payload_sha256="a" * 64,
                status="approved",
                fulfillment_status="pending",
                fulfillment_lease_holder=None,
                fulfillment_lease_epoch=0,
                fulfillment_lease_expires_at=None,
                fulfillment_error=None,
                resolution_note=None,
                resolved_by_member_id=None,
                resolved_by_device_id=None,
                resolution_signed_envelope_json=None,
                resolution_signature_ed25519=None,
                expires_at=now_iso,
                consumed_at=None,
                created_at=now_iso,
                resolved_at=now_iso,
            )
            fallback_receipt = load_approved_merge_receipt(empty_prop, task)
            assert fallback_receipt.coverage_complete is False
    finally:
        db.close()
