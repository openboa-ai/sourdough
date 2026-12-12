"""Unit tests for pure Dulwich tree, expiry, search, surgical-edit, merge, and revert ops."""

from __future__ import annotations

import stat
from typing import TYPE_CHECKING

import pytest
from dulwich.objects import Blob, Commit, Tree
from dulwich.repo import Repo

from sourdough.adapters.git_dulwich_ops import (
    _apply_surgical_edits,
    _collect_tree_files,
    _diff_digest,
    _is_expired_memory,
    _make_commit,
    _resolve_revert_parent,
    _run_three_way,
    _scan_search_candidates,
    _store_nested_tree,
    _three_way_merge_bytes,
    normalize_workspace_path,
    parse_markdown_frontmatter,
)
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.ports import DiffEntry, SurgicalEdit

if TYPE_CHECKING:
    import pathlib


def test_expiry_instant_overlap_surgical_edit_and_unterminated_three_way_merge() -> None:
    """Verify normalized expiry comparison, overlapping edit conflict, and unterminated merge."""
    # Unquoted YAML datetime (`2026-12-12 23:59:59+00:00`) must NOT expire before `T00:00:00Z`!
    meta = parse_markdown_frontmatter("---\nexpires_at: 2026-12-12T23:59:59Z\n---\nbody\n")
    assert _is_expired_memory("memory/notes.md", meta.expires_at, "2026-12-12T00:00:00Z") is False
    assert _is_expired_memory("memory/notes.md", meta.expires_at, "2026-12-13T00:00:00Z") is True
    # Invalid YAML date like Feb 30 falls back cleanly without raising ValueError.
    bad_meta = parse_markdown_frontmatter("---\nexpires_at: 2026-02-30\n---\nbody\n")
    assert bad_meta.expires_at is None

    # Overlapping self-similar target `aa` inside `aaa` MUST raise ConflictError.
    with pytest.raises(ConflictError):
        _apply_surgical_edits("a.txt", b"aaa", [SurgicalEdit(old_text="aa", new_text="X")])

    # Removing trailing newline on one side while the other appends MUST conflict!
    _merged, had_conflict = _three_way_merge_bytes(b"a\nb\n", b"a\nB", b"a\nb\nc\n")
    assert had_conflict is True


def test_tree_unsupported_entry_surrogate_roundtrip_search_budget_and_revert_parent(
    tmp_path: pathlib.Path,
) -> None:
    """Verify symlink rejection, non-UTF-8 path roundtrip, binary search budget, revert parent."""
    repo_dir = tmp_path / "repo.git"
    repo_dir.mkdir()
    repo = Repo.init_bare(str(repo_dir))

    # 1. Symlink entry in Git tree MUST fail closed instead of being silently dropped.
    sym_blob = Blob.from_string(b"target.txt")
    repo.object_store.add_object(sym_blob)
    sym_tree = Tree()
    sym_tree.add(b"link.txt", stat.S_IFLNK, sym_blob.id)
    repo.object_store.add_object(sym_tree)
    with pytest.raises(ValidationError):
        _collect_tree_files(repo, sym_tree.id)

    # 2. Non-UTF-8 filename survives flatten -> rebuild roundtrip via surrogateescape.
    raw_name = b"caf\xe9.txt"
    reg_blob = Blob.from_string(b"hello\n")
    repo.object_store.add_object(reg_blob)
    raw_tree = Tree()
    raw_tree.add(raw_name, 0o100644, reg_blob.id)
    repo.object_store.add_object(raw_tree)
    flat = _collect_tree_files(repo, raw_tree.id)
    rebuilt_id = _store_nested_tree(repo, flat)
    rebuilt_tree = repo.object_store[rebuilt_id]
    assert isinstance(rebuilt_tree, Tree)
    assert [e.path for e in rebuilt_tree.items()] == [raw_name]

    # 3. Binary blobs still count against search max_files and report coverage_complete=False!
    bin_blob = Blob.from_string(b"\x00\x01\x02binary")
    repo.object_store.add_object(bin_blob)
    files_map = {f"bin_{i}.dat": (0o100644, bin_blob.id) for i in range(5)}
    hits, complete = _scan_search_candidates(
        repo,
        files_map,
        list(files_map.keys()),
        query="needle",
        mode="exact",
        max_files=1,
        max_bytes=1,
        timeout_ms=5000,
        now_utc_iso=None,
    )
    assert hits == []
    assert complete is False

    # 4. Out-of-range parent_number raises ValidationError instead of synthesizing empty root!
    c1 = _make_commit(
        repo,
        raw_tree.id,
        [],
        author_name="A",
        author_email="a@example.com",
        message="root\n",
        timestamp=1,
    )
    c2 = _make_commit(
        repo,
        raw_tree.id,
        [c1.id],
        author_name="A",
        author_email="a@example.com",
        message="child\n",
        timestamp=2,
    )
    assert isinstance(_resolve_revert_parent(repo, c2, 1), Commit)
    with pytest.raises(ValidationError):
        _resolve_revert_parent(repo, c2, 2)
    with pytest.raises(ValidationError):
        _resolve_revert_parent(repo, c1, 2)
    with pytest.raises(ValidationError):
        _resolve_revert_parent(repo, c2, 0)
    # Surrogate-escaped non-UTF-8 paths must hash deterministically without UnicodeEncodeError.
    non_utf8_path = b"caf\xe9.txt".decode("utf-8", "surrogateescape")
    digest = _diff_digest(
        [
            DiffEntry(
                path=non_utf8_path,
                mode=0o100644,
                base_blob_sha=None,
                head_blob_sha=reg_blob.id.decode("ascii"),
                status="added",
            )
        ]
    )
    assert len(digest) == 64
    # Significant trailing/leading filename whitespace MUST be preserved, not collapsed!
    assert normalize_workspace_path("report ") == "report "
    assert normalize_workspace_path("dir/report ") == "dir/report "

    # Criss-cross history with multiple merge bases MUST fail closed with ConflictError!
    b_a = Blob.from_string(b"a1\nb0\n")
    b_b = Blob.from_string(b"a0\nb1\n")
    b_ab = Blob.from_string(b"a1\nb1\n")
    for bobj in (b_a, b_b, b_ab):
        repo.object_store.add_object(bobj)
    t_a, t_b, t_ab = Tree(), Tree(), Tree()
    t_a.add(b"f.txt", 0o100644, b_a.id)
    t_b.add(b"f.txt", 0o100644, b_b.id)
    t_ab.add(b"f.txt", 0o100644, b_ab.id)
    for tobj in (t_a, t_b, t_ab):
        repo.object_store.add_object(tobj)
    ca = _make_commit(
        repo, t_a.id, [], author_name="A", author_email="a@e", message="A", timestamp=1
    )
    cb = _make_commit(
        repo, t_b.id, [], author_name="A", author_email="a@e", message="B", timestamp=2
    )
    m1 = _make_commit(
        repo,
        t_ab.id,
        [ca.id, cb.id],
        author_name="A",
        author_email="a@e",
        message="M1",
        timestamp=3,
    )
    m2 = _make_commit(
        repo,
        t_ab.id,
        [cb.id, ca.id],
        author_name="A",
        author_email="a@e",
        message="M2",
        timestamp=4,
    )
    ours = _make_commit(
        repo, t_a.id, [m1.id], author_name="A", author_email="a@e", message="O", timestamp=5
    )
    with pytest.raises(ConflictError, match="Multiple merge bases"):
        _run_three_way(repo, ours, m2)
