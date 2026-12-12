"""Contract tests for `GitProvider` implemented by `DulwichGitProvider`."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.git_dulwich import DulwichGitProvider
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    PayloadTooLargeError,
)
from sourdough.foundation.ids import new_id
from sourdough.foundation.ports import FileChange, SurgicalEdit

if TYPE_CHECKING:
    import pathlib


def test_git_provider_starter_layout_lazy_branch_and_surgical_edits(
    tmp_path: pathlib.Path,
) -> None:
    """Init seeds canonical layout; commit_tree supports lazy branches, surgical edits, and CAS."""
    git = DulwichGitProvider(tmp_path)
    cid = new_id("company")
    main_sha = git.init_company_repo(cid)
    assert main_sha is not None
    assert git.init_company_repo(cid) == main_sha  # Idempotent

    paths = {e.path for e in git.tree_manifest(cid, "main")}
    assert paths == {
        "COMPANY.md",
        ".sourdough/checks.json",
        "skills/learning/SKILL.md",
        "skills/verification/SKILL.md",
    }

    # Hard-denied `.git*` control paths are rejected immediately.
    with pytest.raises(AuthorizationError) as exc_info:
        git.commit_tree(
            cid,
            "task/tsk_1",
            main_sha,
            [FileChange(path=".git/config", content=b"bad")],
            author_name="Agent",
            author_email="a@local",
            message="attempt hijack",
        )
    assert exc_info.value.code == "hard_denied_path"

    # Lazy branch creation on first commit + surgical edit.
    c1 = git.commit_tree(
        cid,
        "task/tsk_1",
        main_sha,
        [FileChange(path="notes/plan.md", content=b"alpha\nbeta\ngamma\n")],
        author_name="Agent",
        author_email="a@local",
        message="create plan",
    )
    assert git.head_sha(cid, "task/tsk_1") == c1

    # Stale expected_head_sha fails CAS.
    with pytest.raises(ConflictError) as cas_err:
        git.commit_tree(
            cid,
            "task/tsk_1",
            main_sha,
            [FileChange(path="notes/plan.md", content=b"stale")],
            author_name="Agent",
            author_email="a@local",
            message="stale write",
        )
    assert cas_err.value.code == "git_cas_conflict"

    # Exact-match surgical edit succeeds; missing/ambiguous targets fail closed.
    c2 = git.commit_tree(
        cid,
        "task/tsk_1",
        c1,
        [FileChange(path="notes/plan.md", edits=(SurgicalEdit("beta", "BETA_2"),))],
        author_name="Agent",
        author_email="a@local",
        message="patch beta",
    )
    assert git.read_file(cid, "task/tsk_1", "notes/plan.md") == b"alpha\nBETA_2\ngamma\n"

    with pytest.raises(ConflictError) as miss_err:
        git.commit_tree(
            cid,
            "task/tsk_1",
            c2,
            [FileChange(path="notes/plan.md", edits=(SurgicalEdit("nope", "x"),))],
            author_name="Agent",
            author_email="a@local",
            message="missing target",
        )
    assert miss_err.value.code == "edit_not_found"

    # Size cap enforced.
    with pytest.raises(PayloadTooLargeError):
        git.commit_tree(
            cid,
            "task/tsk_1",
            c2,
            [FileChange(path="big.bin", content=b"x" * 1024)],
            author_name="Agent",
            author_email="a@local",
            message="oversize",
            max_file_bytes=512,
        )


def test_three_dot_diff_digest_invariance_search_and_expired_memory_stamping(
    tmp_path: pathlib.Path,
) -> None:
    """Three-dot diff digest survives unrelated main moves; expired memory gets stamped."""
    git = DulwichGitProvider(tmp_path)
    cid = new_id("company")
    main0 = git.init_company_repo(cid)
    assert main0 is not None

    git.commit_tree(
        cid,
        "task/a",
        main0,
        [
            FileChange(
                path="memory/pricing.md",
                content=(
                    b"---\n"
                    b"summary: Enterprise pricing tier notes\n"
                    b"updated_at: 2026-01-01T00:00:00.000000Z\n"
                    b"expires_at: 2026-06-01T00:00:00.000000Z\n"
                    b"---\n"
                    b"# Pricing Rules\nAnnual contract minimum is 50k.\n"
                ),
            ),
        ],
        author_name="Agent A",
        author_email="a@local",
        message="add pricing memory",
    )
    diff_before = git.diff(cid, "main", "task/a")
    assert diff_before.changed_paths == ("memory/pricing.md",)

    # Unrelated commit on main must NOT change task/a's three-dot diff digest!
    git.commit_tree(
        cid,
        "main",
        main0,
        [FileChange(path="docs/unrelated.md", content=b"unrelated main update\n")],
        author_name="Owner",
        author_email="owner@local",
        message="unrelated main commit",
    )
    diff_after = git.diff(cid, "main", "task/a")
    assert diff_after.diff_digest_sha256 == diff_before.diff_digest_sha256

    # Mechanical [EXPIRED] stamping in both read_file and search.
    raw_expired = git.read_file(
        cid,
        "task/a",
        "memory/pricing.md",
        now_utc_iso="2026-12-01T00:00:00.000000Z",
    ).decode("utf-8")
    assert raw_expired.startswith("[EXPIRED as of 2026-06-01 — verify before trusting]")

    ranked = git.search(
        cid,
        "task/a",
        "enterprise pricing contract",
        mode="ranked",
        now_utc_iso="2026-12-01T00:00:00.000000Z",
    )
    assert ranked.coverage_complete is True
    assert ranked.results[0].path == "memory/pricing.md"
    assert ranked.results[0].expired is True
    assert "[EXPIRED as of 2026-06-01]" in ranked.results[0].snippet

    # Exact mode + honest coverage_complete=False when max_files cap hits.
    capped = git.search(cid, "task/a", "Annual contract", mode="exact", max_files=1)
    assert capped.coverage_complete is False


def test_merge_trailer_pagination_revert_restore_and_archive_roundtrip(
    tmp_path: pathlib.Path,
) -> None:
    """Squash merge writes Sourdough-Merge-Id, paginates scan, reverts/restores, and exports."""
    git = DulwichGitProvider(tmp_path)
    cid = new_id("company")
    main0 = git.init_company_repo(cid)
    assert main0 is not None

    git.commit_tree(
        cid,
        "task/t1",
        main0,
        [FileChange(path="src/app.py", content=b"v = 1\n")],
        author_name="Agent",
        author_email="a@local",
        message="add app",
    )
    m1 = git.merge_branch(
        cid,
        "task/t1",
        main0,
        "tsk_merge_1",
        author_name="Agent",
        author_email="a@local",
        message="Merge task 1",
    )
    git.commit_tree(
        cid,
        "task/t2",
        m1,
        [FileChange(path="src/app.py", content=b"v = 2\n")],
        author_name="Agent",
        author_email="a@local",
        message="bump app",
    )
    m2 = git.merge_branch(
        cid,
        "task/t2",
        m1,
        "tsk_merge_2",
        author_name="Agent",
        author_email="a@local",
        message="Merge task 2",
    )

    # Paginated find_merge_commit with page_limit=1 must find tsk_merge_1 on page 2.
    p1 = git.find_merge_commit(cid, "tsk_merge_1", main0, page_limit=1)
    assert p1.commit_sha is None
    assert p1.scan_complete is False
    assert p1.next_cursor is not None
    p2 = git.find_merge_commit(cid, "tsk_merge_1", main0, page_limit=1, cursor=p1.next_cursor)
    assert p2.commit_sha == m1
    assert p2.scan_complete is True

    # Reverting m1 conflicts with m2 because both modified src/app.py!
    with pytest.raises(ConflictError) as conflict_err:
        git.revert_commit(
            cid,
            m1,
            m2,
            author_name="Owner",
            author_email="o@local",
            message="undo t1",
        )
    assert conflict_err.value.code == "undo_merge_conflict"
    assert conflict_err.value.details["conflicting_paths"] == ["src/app.py"]

    # Reverting latest commit m2 succeeds cleanly -> src/app.py back to v = 1.
    m3 = git.revert_commit(
        cid,
        m2,
        m2,
        author_name="Owner",
        author_email="o@local",
        message="undo t2",
    )
    assert git.read_file(cid, "main", "src/app.py") == b"v = 1\n"

    # Non-force restore_tree back to main0 removes src/app.py while preserving history.
    m4 = git.restore_tree(
        cid,
        main0,
        m3,
        author_name="Owner",
        author_email="o@local",
        message="restore to initial",
    )
    assert m4 != main0
    assert "src/app.py" not in {e.path for e in git.tree_manifest(cid, "main")}

    # Lossless archive export/import round-trip into a second company.
    archive = git.export_archive(cid)
    cid2 = new_id("company")
    assert git.init_company_repo(cid2, empty=True) is None
    imported_head = git.import_archive(cid2, archive)
    assert imported_head == m4
    assert git.read_file(cid2, "main", "COMPANY.md") == git.read_file(cid, "main", "COMPANY.md")
