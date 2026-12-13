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


def test_format_check_failure_output_preserves_stdout_clips_and_scrubs() -> None:
    """Standing check failure details must preserve stdout-only errors, clip head+tail, & scrub."""
    from sourdough.company.merge_gated_fulfillment import format_check_failure_output
    from sourdough.foundation.scrubbing import SecretScrubber

    scrubber = SecretScrubber()
    scrubber.register("top-secret-token-987654")

    # 1. stdout-only diagnostics (e.g., pytest/mypy) are preserved and scrubbed.
    out_only = format_check_failure_output(
        stderr="",
        stdout="FAILED tests/test_ops.py::test_dispatch - bearer top-secret-token-987654\n",
        scrubber=scrubber,
    )
    assert "FAILED tests/test_ops.py::test_dispatch" in out_only
    assert "top-secret-token-987654" not in out_only

    # 2. Combined stderr + stdout includes both streams clearly.
    both = format_check_failure_output(
        stderr="RuntimeWarning: slow profile",
        stdout="AssertionError: expected 135 got 101",
        scrubber=scrubber,
    )
    assert "stderr: RuntimeWarning: slow profile" in both
    assert "stdout: AssertionError: expected 135 got 101" in both

    # 3. Long output retains both opening error header and closing summary line.
    long_out = "HEADER_FAIL_LINE\n" + ("x" * 1200) + "\nFINAL_SUMMARY_1_FAILED"
    clipped = format_check_failure_output(stderr="", stdout=long_out, scrubber=scrubber)
    assert len(clipped) <= 800
    assert "HEADER_FAIL_LINE" in clipped
    assert "FINAL_SUMMARY_1_FAILED" in clipped

    # 4. Empty streams render honestly rather than blank trailing colon.
    assert format_check_failure_output(stderr="  \n", stdout="", scrubber=scrubber) == "(no output)"

    # 5. Small/negative max_chars never exceed bound; unused stderr budget flows into stdout.
    assert (
        format_check_failure_output(stderr="err", stdout="out", scrubber=scrubber, max_chars=0)
        == ""
    )
    assert (
        format_check_failure_output(stderr="err", stdout="out", scrubber=scrubber, max_chars=-5)
        == ""
    )
    for cap in (5, 19, 40, 82):
        bounded = format_check_failure_output(
            stderr="E" * 60, stdout="O" * 60, scrubber=scrubber, max_chars=cap
        )
        assert len(bounded) <= cap
    reallocated = format_check_failure_output(
        stderr="warn: 1 line", stdout="A" * 600, scrubber=scrubber, max_chars=800
    )
    assert len(reallocated) <= 800
    assert reallocated.count("A") == 600


async def test_standing_check_runner_reports_scrubbed_stdout_only_failure(
    tmp_path: pathlib.Path,
) -> None:
    """End-to-end StandingCheckRunner surfaces scrubbed stdout diagnostics when stderr is empty."""
    from contextlib import closing
    from decimal import Decimal

    from sourdough.company.merge_gated_fulfillment import StandingCheckRunner
    from sourdough.foundation.ports import ExecResult
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import CancellationToken
    from tests.unit.test_company_use_cases_monitor import _bootstrap, _StubSbx

    class _StdoutFailSbx(_StubSbx):
        async def exec(self, *_args: object, **_kwargs: object) -> ExecResult:
            return ExecResult(
                1,
                "FAILED_STDOUT_CHECK secret-check-value-9999\n",
                "",
                False,
                False,
                Decimal("0.1"),
            )

    cid, clock, cfg, db, git, _, _, _, _, _, _, agent = _bootstrap(tmp_path)
    scrubber = SecretScrubber(["secret-check-value-9999"])
    with closing(db):
        main0 = git.head_sha(cid, "main")
        assert main0 is not None
        checks_json = (
            b'{"checks":[{"name":"stdout_only","argv":["pytest"],"path_globs":["workspace/**"]}]}'
        )
        main1 = git.commit_tree(
            cid,
            "main",
            main0,
            (FileChange(path=".sourdough/checks.json", content=checks_json),),
            author_name="Owner",
            author_email="o@local",
            message="add stdout-only standing check",
        )
        git.create_branch(cid, "task/tsk_chk", main1)
        git.commit_tree(
            cid,
            "task/tsk_chk",
            main1,
            (FileChange(path="workspace/out.txt", content=b"draft\n"),),
            author_name="Ops",
            author_email="ops@local",
            message="draft",
        )
        runner = StandingCheckRunner(
            company_id=cid,
            db=db,
            git=git,
            sandbox=_StdoutFailSbx(),
            config=cfg,
            clock=clock,
            scrubber=scrubber,
        )
        res = await runner.run_standing_checks(
            pinned_main_sha=main1,
            branch_ref="task/tsk_chk",
            changed_paths=("workspace/out.txt",),
            sandbox_image="python:3.14-slim",
            task_id="tsk_chk",
            session_id="ses_chk",
            agent_id=agent,
            company_policy=CompanyPolicy(),
            agent_policy=AgentPolicy(),
            trace_id="trc_chk",
            cancel_token=CancellationToken(),
            bypass_operating_budget=True,
        )
        assert res.checks_run == 1
        assert res.checks_passed == 0
        assert res.failed_check is not None
        assert "FAILED_STDOUT_CHECK" in res.failed_check
        assert "secret-check-value-9999" not in res.failed_check
