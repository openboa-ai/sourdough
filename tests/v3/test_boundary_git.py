"""Real-substrate contract tests for zero-trust host-staged `boundary/git_cli.py`."""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

import pytest

from sourdough.boundary.git_cli import GitWorkspace
from sourdough.kernel.errors import ConflictError, NotFoundError, ValidationError

if TYPE_CHECKING:
    import pathlib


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
        ws.prepare_worker_clone("ses_bad", mode="invalid_mode")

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
