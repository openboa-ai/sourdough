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

    from dulwich.objects import ObjectID
    from dulwich.repo import Repo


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
    assert git.changed_paths(cid, m3, m4, limit=8) == ("src/app.py",)

    # Lossless archive export/import round-trip into a second company.
    archive = git.export_archive(cid)
    cid2 = new_id("company")
    assert git.init_company_repo(cid2, empty=True) is None
    imported_head = git.import_archive(cid2, archive)
    assert imported_head == m4
    assert git.read_file(cid2, "main", "COMPANY.md") == git.read_file(cid, "main", "COMPANY.md")

    # Importing into an already-populated company repo MUST fail closed without mutating it.
    with pytest.raises(ConflictError) as pop_err:
        git.import_archive(cid2, archive)
    assert pop_err.value.code == "workspace_already_populated"
    assert git.head_sha(cid2, "main") == m4


def test_git_archive_config_counts_toward_budget_and_init_race_returns_winner(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify oversized discarded config fails byte cap and raced init returns winning main SHA."""
    import io
    import tarfile

    git = DulwichGitProvider(tmp_path / "tight", max_import_bytes=1024)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        cfg_bytes = b"#" * 2048
        info = tarfile.TarInfo(name="workspace.git/config")
        info.size = len(cfg_bytes)
        tar.addfile(info, io.BytesIO(cfg_bytes))

    cid_cfg = new_id("company")
    with pytest.raises(PayloadTooLargeError) as cap_err:
        git.import_archive(cid_cfg, buf.getvalue())
    assert cap_err.value.code == "workspace_archive_too_large"

    # Simulate a concurrent init_company_repo losing add_if_new race: must return existing main SHA.
    git_race = DulwichGitProvider(tmp_path / "race")
    cid_race = new_id("company")
    winner_sha = git_race.init_company_repo(cid_race)
    assert winner_sha is not None

    git_loser = DulwichGitProvider(tmp_path / "race")
    orig_resolve = git_loser._resolve_commit_oid
    calls = 0

    def _raced_resolve(repo: Repo, ref: str) -> ObjectID | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return orig_resolve(repo, ref)

    monkeypatch.setattr(git_loser, "_resolve_commit_oid", _raced_resolve)
    assert git_loser.init_company_repo(cid_race) == winner_sha
    assert calls == 2


def test_git_import_rejects_dangling_refs_and_search_bounds_traversal(
    tmp_path: pathlib.Path,
) -> None:
    """Verify truncated archive with dangling ref fails staging and search stays bounded."""
    import io
    import tarfile

    from sourdough.foundation.errors import ValidationError

    git = DulwichGitProvider(tmp_path / "integrity")
    cid_src = new_id("company")
    sha0 = git.init_company_repo(cid_src)
    assert sha0 is not None
    # Export valid archive, then strip all loose/pack objects while keeping refs/heads/main.
    valid_archive = git.export_archive(cid_src)
    stripped_buf = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(valid_archive), mode="r:gz") as src_tar,
        tarfile.open(fileobj=stripped_buf, mode="w:gz") as dst_tar,
    ):
        for member in src_tar.getmembers():
            if "/objects/" in member.name and member.isreg():
                continue
            fh = src_tar.extractfile(member) if member.isreg() else None
            dst_tar.addfile(member, fh)

    cid_dst = new_id("company")
    with pytest.raises(ValidationError) as corrupt_err:
        git.import_archive(cid_dst, stripped_buf.getvalue())
    assert corrupt_err.value.code == "invalid_workspace_archive"
    # Destination repo was never installed, so a valid import into cid_dst still succeeds!
    assert git.import_archive(cid_dst, valid_archive) == sha0

    # Add two files under docs/ and verify bounded search with path_prefix + max_files=1.
    sha1 = git.commit_tree(
        cid_dst,
        "main",
        sha0,
        (
            FileChange(path="docs/a.md", content=b"needle one\n"),
            FileChange(path="docs/b.md", content=b"needle two\n"),
            FileChange(path="other/c.md", content=b"needle three\n"),
        ),
        author_name="Owner",
        author_email="o@local",
        message="seed search files",
    )
    assert sha1 != sha0
    res_capped = git.search(cid_dst, "main", "needle", path_prefix="docs", max_files=1)
    assert len(res_capped.results) == 1
    assert res_capped.results[0].path == "docs/a.md"
    assert res_capped.coverage_complete is False

    res_single = git.search(cid_dst, "main", "needle", path_prefix="docs/b.md", max_files=1)
    assert [h.path for h in res_single.results] == ["docs/b.md"]
    assert res_single.coverage_complete is True

    # Exported tar archives refs before objects so concurrent writers cannot create dangling refs.
    archive_ordered = git.export_archive(cid_dst)
    with tarfile.open(fileobj=io.BytesIO(archive_ordered), mode="r:gz") as check_tar:
        names = [m.name for m in check_tar.getmembers()]
    refs_idx = next(i for i, n in enumerate(names) if n == "workspace.git/refs")
    objs_idx = next(i for i, n in enumerate(names) if n == "workspace.git/objects")
    assert refs_idx < objs_idx

    # Importing a repo containing a Git symlink tree entry (0o120000) fails closed in staging.
    from dulwich.objects import Blob, Commit, Tree
    from dulwich.refs import Ref
    from dulwich.repo import Repo as DulwichRepo

    bad_dir = tmp_path / "symlink_src" / "workspace.git"
    bad_dir.mkdir(parents=True)
    bad_repo = DulwichRepo.init_bare(str(bad_dir))
    try:
        target_blob = Blob.from_string(b"/etc/passwd")
        bad_repo.object_store.add_object(target_blob)
        bad_tree = Tree()
        bad_tree.add(b"escape", 0o120000, target_blob.id)
        bad_repo.object_store.add_object(bad_tree)
        bad_commit = Commit()
        bad_commit.tree = bad_tree.id
        bad_commit.parents = []
        bad_commit.author = bad_commit.committer = b"Test <t@local>"
        bad_commit.author_time = bad_commit.commit_time = 1_700_000_000
        bad_commit.author_timezone = bad_commit.commit_timezone = 0
        bad_commit.encoding = b"UTF-8"
        bad_commit.message = b"symlink\n"
        bad_repo.object_store.add_object(bad_commit)
        bad_repo.refs[Ref(b"refs/heads/main")] = bad_commit.id
    finally:
        bad_repo.close()

    bad_buf = io.BytesIO()
    with tarfile.open(fileobj=bad_buf, mode="w:gz") as bad_tar:
        bad_tar.add(bad_dir, arcname="workspace.git")
    cid_sym = new_id("company")
    with pytest.raises(ValidationError) as sym_err:
        git.import_archive(cid_sym, bad_buf.getvalue())
    assert sym_err.value.code == "git_unsupported_tree_entry"
    assert git.import_archive(cid_sym, valid_archive) == sha0


def test_git_import_bounds_pax_header_stream_and_validates_edge_types(
    tmp_path: pathlib.Path,
) -> None:
    """Verify PAX header bombs fail pre-parse byte cap and wrong Git edge types fail closed."""
    import io
    import tarfile

    from dulwich.objects import Blob, Commit, Tree
    from dulwich.refs import Ref
    from dulwich.repo import Repo as DulwichRepo

    from sourdough.foundation.errors import ValidationError

    # 1. Oversized PAX extended header must fail stream cap before tar metadata parsing.
    tight_git = DulwichGitProvider(tmp_path / "pax_cap", max_import_bytes=4096)
    pax_buf = io.BytesIO()
    with tarfile.open(fileobj=pax_buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo(name="workspace.git/HEAD")
        info.pax_headers = {"comment": "X" * 32_768}
        payload = b"ref: refs/heads/main\n"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    with pytest.raises(PayloadTooLargeError) as pax_err:
        tight_git.import_archive(new_id("company"), pax_buf.getvalue())
    assert pax_err.value.code == "workspace_archive_too_large"

    # 2. Commit whose tree points to a Blob (instead of Tree) must be rejected on import.
    git = DulwichGitProvider(tmp_path / "edge_types")
    bad_tree_dir = tmp_path / "commit_blob_tree" / "workspace.git"
    bad_tree_dir.mkdir(parents=True)
    r1 = DulwichRepo.init_bare(str(bad_tree_dir))
    try:
        blob = Blob.from_string(b"not a tree")
        r1.object_store.add_object(blob)
        commit = Commit()
        commit.tree = blob.id
        commit.parents = []
        commit.author = commit.committer = b"Test <t@local>"
        commit.author_time = commit.commit_time = 1_700_000_000
        commit.author_timezone = commit.commit_timezone = 0
        commit.encoding = b"UTF-8"
        commit.message = b"bad tree pointer\n"
        r1.object_store.add_object(commit)
        r1.refs[Ref(b"refs/heads/main")] = commit.id
    finally:
        r1.close()
    buf1 = io.BytesIO()
    with tarfile.open(fileobj=buf1, mode="w:gz") as tar:
        tar.add(bad_tree_dir, arcname="workspace.git")
    with pytest.raises(ValidationError) as err1:
        git.import_archive(new_id("company"), buf1.getvalue())
    assert err1.value.code == "invalid_workspace_archive"

    # 3. Branch ref pointing directly to a Blob (instead of Commit) must be rejected on import.
    bad_ref_dir = tmp_path / "branch_blob" / "workspace.git"
    bad_ref_dir.mkdir(parents=True)
    r2 = DulwichRepo.init_bare(str(bad_ref_dir))
    try:
        blob2 = Blob.from_string(b"not a commit")
        r2.object_store.add_object(blob2)
        r2.refs[Ref(b"refs/heads/main")] = blob2.id
    finally:
        r2.close()
    buf2 = io.BytesIO()
    with tarfile.open(fileobj=buf2, mode="w:gz") as tar:
        tar.add(bad_ref_dir, arcname="workspace.git")
    with pytest.raises(ValidationError) as err2:
        git.import_archive(new_id("company"), buf2.getvalue())
    assert err2.value.code == "invalid_workspace_archive"

    # 4. Tree regular-file entry pointing to a Tree (instead of Blob) must be rejected on import.
    bad_entry_dir = tmp_path / "reg_points_to_tree" / "workspace.git"
    bad_entry_dir.mkdir(parents=True)
    r3 = DulwichRepo.init_bare(str(bad_entry_dir))
    try:
        sub_tree = Tree()
        r3.object_store.add_object(sub_tree)
        root_tree = Tree()
        root_tree.add(b"file.txt", 0o100644, sub_tree.id)
        r3.object_store.add_object(root_tree)
        commit3 = Commit()
        commit3.tree = root_tree.id
        commit3.parents = []
        commit3.author = commit3.committer = b"Test <t@local>"
        commit3.author_time = commit3.commit_time = 1_700_000_000
        commit3.author_timezone = commit3.commit_timezone = 0
        commit3.encoding = b"UTF-8"
        commit3.message = b"reg to tree\n"
        r3.object_store.add_object(commit3)
        r3.refs[Ref(b"refs/heads/main")] = commit3.id
    finally:
        r3.close()
    buf3 = io.BytesIO()
    with tarfile.open(fileobj=buf3, mode="w:gz") as tar:
        tar.add(bad_entry_dir, arcname="workspace.git")
    with pytest.raises(ValidationError) as err3:
        git.import_archive(new_id("company"), buf3.getvalue())
    assert err3.value.code == "invalid_workspace_archive"


def test_git_export_filters_hooks_rejects_unrelated_diff_and_sha_branch_names(
    tmp_path: pathlib.Path,
) -> None:
    """Verify export omits hooks, unrelated diff conflicts, and 40-hex branch names fail."""
    from sourdough.foundation.errors import ConflictError, ValidationError

    git = DulwichGitProvider(tmp_path / "hardened")
    cid = new_id("company")
    sha0 = git.init_company_repo(cid)
    assert sha0 is not None

    # 1. Sample hooks inside workspace.git/hooks MUST be excluded on export so round-trip succeeds!
    hooks_dir = tmp_path / "hardened" / "companies" / cid / "workspace.git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "pre-receive.sample").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exported = git.export_archive(cid)
    cid_rt = new_id("company")
    assert git.import_archive(cid_rt, exported) == sha0

    # 2. Unrelated histories (orphan branch with expected_head_sha=None) MUST conflict on diff().
    orphan_sha = git.commit_tree(
        cid,
        "orphan/root",
        None,
        (FileChange(path="ORPHAN.md", content=b"isolated\n"),),
        author_name="Owner",
        author_email="o@local",
        message="orphan root",
    )
    assert orphan_sha != sha0
    with pytest.raises(ConflictError) as diff_err:
        git.diff(cid, "main", "orphan/root")
    assert diff_err.value.code == "git_unrelated_histories"

    # 3. 40-hex branch names ambiguous with commit SHAs MUST be rejected cleanly.
    with pytest.raises(ValidationError) as branch_err:
        git.create_branch(cid, "a" * 40, sha0)
    assert branch_err.value.code == "invalid_git_ref"


def test_same_second_merge_bases_preserve_only_independent_ancestors(
    tmp_path: pathlib.Path,
) -> None:
    """A busy branch can have two common ancestors but only one *best* ancestor."""
    from dulwich.objects import Commit, Tree
    from dulwich.refs import Ref
    from dulwich.repo import Repo as DulwichRepo

    git = DulwichGitProvider(tmp_path)
    cid = new_id("company")
    git.init_company_repo(cid, empty=True)
    with DulwichRepo(str(tmp_path / "companies" / cid / "workspace.git")) as repo:
        tree = Tree()
        repo.object_store.add_object(tree)

        def node(name: str, *parents: Commit) -> Commit:
            commit = Commit()
            commit.tree = tree.id
            commit.parents = [p.id for p in parents]
            commit.author = commit.committer = b"A <a@a>"
            commit.author_time = commit.commit_time = 1700000000
            commit.author_timezone = commit.commit_timezone = 0
            commit.message = name.encode()
            repo.object_store.add_object(commit)
            repo.refs[Ref(b"refs/heads/" + name.encode())] = commit.id
            return commit

        initial = node("O1")
        main = node("M", node("A", initial))
        task = node("T", initial)
        node("C", task, main)
        later = node("N0", main)
        crossed = node("X", main, task)

    for ref in ("M", "N0"):
        assert git.diff(cid, ref, "C").merge_base_sha == main.id.decode()
    result = git.merge_into_branch(
        cid, "C", "N0", later.id.decode(), author_name="A", author_email="a@a"
    )
    assert result.merged_commit_sha is not None
    with pytest.raises(ConflictError) as diff_error:
        git.diff(cid, "X", "C")
    with pytest.raises(ConflictError) as merge_error:
        git.merge_into_branch(
            cid, "C", "X", crossed.id.decode(), author_name="A", author_email="a@a"
        )
    assert diff_error.value.code == merge_error.value.code == "criss_cross_merge_ambiguous"
    assert git.head_sha(cid, "X") == crossed.id.decode()
