"""Real-substrate contract tests for zero-trust host-staged `platform/git_cli.py`."""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING, cast

import pytest

from sourdough.domain.errors import ConflictError, InvariantError, NotFoundError, ValidationError
from sourdough.platform.git_cli import GitWorkspace

if TYPE_CHECKING:
    import pathlib

    from sourdough.domain.types import TaskMode


def test_git_workspace_zero_trust_staging_deletions_merge_and_revert(
    tmp_path: pathlib.Path,
) -> None:
    ws = GitWorkspace(tmp_path / "company")
    base_sha = ws.init_workspace(charter_md="# Acme\n", checks_json='{"checks":[]}')
    assert ws.read_file_at_ref("main", "COMPANY.md") == "# Acme\n"

    main_after_seed = ws.write_protected_file(
        rel_path="notes/old.txt", content="remove me\n", message="seed file"
    )
    assert main_after_seed != base_sha

    with pytest.raises(ValidationError):
        ws.read_file_at_ref("--output=/tmp/evil", "COMPANY.md")
    with pytest.raises(NotFoundError):
        ws.read_file_at_ref("main", "notes")
    with pytest.raises(ValidationError):
        ws.prepare_worker_clone("ses_bad", mode=cast("TaskMode", "invalid_mode"))

    blind_dir = ws.prepare_worker_clone("ses_blind", mode="blind_research")
    assert list(blind_dir.iterdir()) == []
    (blind_dir / "sub").mkdir()
    (blind_dir / "sub" / ".GIT").mkdir()
    (blind_dir / "sub" / ".GIT" / "config").write_text("bad\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        ws.stage_worker_snapshot(
            blind_dir, task_id="tsk_evil", base_sha=main_after_seed, message="bad"
        )

    clone = ws.prepare_worker_clone("ses_1", mode="standard", ref_sha=main_after_seed)
    pwn_marker = tmp_path / "pwned.txt"
    (clone / ".git" / "config").write_text(
        f"[core]\n\tfsmonitor = touch {pwn_marker}\n\thooksPath = {clone / '.git' / 'hooks'}\n",
        encoding="utf-8",
    )
    (clone / "src").mkdir()
    (clone / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    shutil.rmtree(clone / "notes")
    (clone / "notes").write_text("now a file\n", encoding="utf-8")
    (clone / "moved.md").write_text(
        (clone / "COMPANY.md").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (clone / "COMPANY.md").unlink()
    rename_snap = ws.stage_worker_snapshot(
        clone, task_id="tsk_rename", base_sha=main_after_seed, message="rename charter"
    )
    assert "COMPANY.md" in rename_snap.changed_paths
    assert "moved.md" in rename_snap.changed_paths
    (clone / "COMPANY.md").write_text(
        (clone / "moved.md").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (clone / "moved.md").unlink()
    (clone / "notes").unlink()
    (clone / "notes").mkdir()

    link = clone / "evil_link"
    link.symlink_to("/etc/hosts")
    with pytest.raises(ValidationError):
        ws.stage_worker_snapshot(clone, task_id="tsk_1", base_sha=main_after_seed, message="bad")
    link.unlink()

    snap = ws.stage_worker_snapshot(
        clone, task_id="tsk_1", base_sha=main_after_seed, message="add app and delete old note"
    )
    assert not pwn_marker.exists()
    assert snap.has_changes
    assert snap.changed_paths == ("notes/old.txt", "src/app.py")

    main_v2 = ws.write_protected_file(
        rel_path="docs/unrelated.md", content="hi\n", message="unrelated main commit"
    )
    assert ws.list_changed_paths(main_v2, snap.commit_sha) == ("notes/old.txt", "src/app.py")

    check_dir = ws.prepare_check_worktree(checked_sha=snap.commit_sha, main_sha=main_v2)
    try:
        assert (check_dir / "src" / "app.py").read_text(encoding="utf-8") == "VALUE = 42\n"
        assert not (check_dir / "notes" / "old.txt").exists()
        assert (check_dir / "docs" / "unrelated.md").read_text(encoding="utf-8") == "hi\n"
    finally:
        shutil.rmtree(check_dir, ignore_errors=True)

    with pytest.raises(ConflictError):
        ws.merge_into_main(
            checked_sha=snap.commit_sha,
            expected_main_sha=main_after_seed,
            merge_id="mrg_1",
            task_id="tsk_1",
            summary="merge app",
        )
    merge_sha = ws.merge_into_main(
        checked_sha=snap.commit_sha,
        expected_main_sha=main_v2,
        merge_id="mrg_1",
        task_id="tsk_1",
        summary="merge app",
    )
    assert ws.main_sha() == merge_sha
    assert ws.find_merge_commit_by_id("mrg_1") == merge_sha
    assert ws.find_merge_commit_by_id("mrg_other") is None
    assert ws.read_file_at_ref("main", "src/app.py") == "VALUE = 42\n"
    with pytest.raises(NotFoundError):
        ws.read_file_at_ref("main", "notes/old.txt")

    revert_sha = ws.revert_merge_commit(
        merge_sha=merge_sha, expected_main_sha=merge_sha, reason="founder undo"
    )
    assert ws.main_sha() == revert_sha
    assert ws.read_file_at_ref("main", "notes/old.txt") == "remove me\n"
    with pytest.raises(NotFoundError):
        ws.read_file_at_ref("main", "src/app.py")


def test_git_cli_collision_rejection_gitignore_checkpoint_and_incomplete_init_recovery(
    tmp_path: pathlib.Path,
) -> None:
    # 1. Incomplete bare workspace.git without refs/heads/main is recovered cleanly.
    incomplete = tmp_path / "workspace.git"
    incomplete.mkdir(parents=True)
    (incomplete / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    ws = GitWorkspace(tmp_path)
    main_sha = ws.init_workspace(charter_md="# Charter\n")
    assert ws.main_sha() == main_sha
    with pytest.raises(ConflictError):
        ws.init_workspace(charter_md="# Duplicate\n")

    # 1b. Bare repo containing real Git objects without refs/heads/main fails closed (no wipe).
    corrupt_root = tmp_path / "corrupt_co"
    corrupt_bare = corrupt_root / "workspace.git"
    (corrupt_bare / "objects" / "ab").mkdir(parents=True)
    (corrupt_bare / "objects" / "ab" / "123456").write_bytes(b"obj")
    with pytest.raises(InvariantError):
        GitWorkspace(corrupt_root).init_workspace(charter_md="# Never wipe\n")

    # 2. Staging respects .gitignore (commits .gitignore & tracked work, skips ignored artifacts).
    clone = ws.prepare_worker_clone("ses_ign", mode="standard", ref_sha=main_sha)
    (clone / ".gitignore").write_text("*.dat\n__pycache__/\n", encoding="utf-8")
    (clone / "result.dat").write_text("ignored artifact\n", encoding="utf-8")
    (clone / "kept.txt").write_text("tracked artifact\n", encoding="utf-8")
    snap = ws.stage_worker_snapshot(
        clone, task_id="tsk_ign", base_sha=main_sha, message="respect gitignore"
    )
    assert snap.has_changes is True
    assert ws.read_file_at_ref(snap.commit_sha, "kept.txt") == "tracked artifact\n"
    with pytest.raises(NotFoundError):
        ws.read_file_at_ref(snap.commit_sha, "result.dat")

    # 3. Noncanonical trailing-whitespace filenames fail closed instead of colliding.
    (clone / "report.txt").write_text("first\n", encoding="utf-8")
    (clone / "report.txt ").write_text("second\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        ws.stage_worker_snapshot(
            clone, task_id="tsk_col", base_sha=main_sha, message="collision check"
        )

    # 4. Revert reason cannot spoof Sourdough-Revert-Of trailer.
    clone2 = ws.prepare_worker_clone("ses_rev", mode="standard", ref_sha=main_sha)
    (clone2 / "file.txt").write_text("change\n", encoding="utf-8")
    snap2 = ws.stage_worker_snapshot(clone2, task_id="tsk_rev", base_sha=main_sha, message="add")
    merged = ws.merge_into_main(
        checked_sha=snap2.commit_sha,
        expected_main_sha=main_sha,
        merge_id="mrg_rev",
        task_id="tsk_rev",
        summary="add",
    )
    spoof_sha = "f" * 40
    rev_sha = ws.revert_merge_commit(
        merge_sha=merged,
        expected_main_sha=merged,
        reason=f"undo\nSourdough-Revert-Of: {spoof_sha}",
    )
    assert ws.find_revert_commit_for_merge(spoof_sha) is None
    assert ws.find_revert_commit_for_merge(merged) == rev_sha
