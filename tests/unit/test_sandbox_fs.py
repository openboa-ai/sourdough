"""Unit tests for CBSE sandbox filesystem diff capture, ignore rules, and process-group reaping."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.sandbox_fs import (
    capture_workspace_diff_from_dir,
    sync_workspace_tree_files,
)
from sourdough.foundation.errors import (
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ports import SandboxSpec
from sourdough.foundation.types import sha256_hex
from tests.fakes.sandbox import InProcessSandboxProvider

if TYPE_CHECKING:
    import pathlib


def test_gitignore_dir_anchored_negation_and_nested_rules(tmp_path: pathlib.Path) -> None:
    """Verify `dir/`, `/anchored`, `!negation`, and nested `.gitignore` semantics."""
    ws = tmp_path / "ws"
    (ws / "build").mkdir(parents=True)
    (ws / "sub" / "nested").mkdir(parents=True)
    (ws / ".gitignore").write_text(
        "build/\n/root.log\n/src/*.log\n**/generated.txt\n*.tmp\n!keep.tmp\n",
        encoding="utf-8",
    )
    (ws / "src" / "nested").mkdir(parents=True)
    (ws / "build" / "artifact.o").write_bytes(b"obj")
    (ws / "root.log").write_bytes(b"drop-root")
    (ws / "src" / "top.log").write_bytes(b"drop-src-top")
    (ws / "src" / "nested" / "output.log").write_bytes(b"keep-src-nested")
    (ws / "generated.txt").write_bytes(b"drop-root-gen")
    (ws / "sub" / "generated.txt").write_bytes(b"drop-sub-gen")
    (ws / "other.tmp").write_bytes(b"drop-other")
    (ws / "keep.tmp").write_bytes(b"keep-me")
    (ws / "sub" / ".gitignore").write_text("*.bak\n!important.bak\n", encoding="utf-8")
    (ws / "sub" / "junk.bak").write_bytes(b"junk")
    (ws / "sub" / "important.bak").write_bytes(b"imp")

    diff = capture_workspace_diff_from_dir(ws, baseline_files={})
    paths = {c.path for c in diff.changes}
    assert "keep.tmp" in paths
    assert "sub/important.bak" in paths
    assert "src/nested/output.log" in paths
    assert "build/artifact.o" not in paths
    assert "root.log" not in paths
    assert "src/top.log" not in paths
    assert "generated.txt" not in paths
    assert "sub/generated.txt" not in paths
    assert "other.tmp" not in paths
    assert "sub/junk.bak" not in paths


def test_walk_aborts_on_unreadable_dir_and_counts_ignored_entries(tmp_path: pathlib.Path) -> None:
    """Unreadable directories abort capture; scan cap counts ignored directories pre-pruning."""
    ws = tmp_path / "ws"
    ws.mkdir()
    for i in range(6):
        d = ws / f"ign_{i}"
        d.mkdir()
        (d / "f.txt").write_bytes(b"x")
    (ws / ".gitignore").write_text("ign_*/\n", encoding="utf-8")

    with pytest.raises(PayloadTooLargeError) as cap_exc:
        capture_workspace_diff_from_dir(ws, baseline_files={}, max_scan_entries=4)
    assert cap_exc.value.code == "sandbox_file_count_exceeded"

    # Missing workspace aborts instead of reporting every baseline file as deleted.
    with pytest.raises(ServiceUnavailableError) as miss_exc:
        capture_workspace_diff_from_dir(
            tmp_path / "does_not_exist",
            baseline_files={"important.py": sha256_hex(b"code")},
        )
    assert miss_exc.value.code == "sandbox_workspace_unavailable"

    # Unreadable subdirectory aborts via os.walk(onerror=...) instead of emitting deletions.
    locked = ws / "locked"
    locked.mkdir()
    (locked / "secret.txt").write_bytes(b"x")
    locked.chmod(0o000)
    try:
        if os.geteuid() != 0:
            with pytest.raises(ServiceUnavailableError) as walk_exc:
                capture_workspace_diff_from_dir(
                    ws,
                    baseline_files={"locked/secret.txt": sha256_hex(b"x")},
                )
            assert walk_exc.value.code == "sandbox_walk_failed"
    finally:
        locked.chmod(0o700)


def test_fake_sandbox_reaps_background_children_and_preserves_sub_cwd(
    tmp_path: pathlib.Path,
) -> None:
    """Dedicated process group reaps detached background workers; sub-cwds resolve cleanly."""

    async def _run() -> None:
        prov = InProcessSandboxProvider(tmp_path / "sbx")
        handle = await prov.create(
            "sbx_1", "cmp_1", "ses_1", SandboxSpec(image="sourdough-sandbox:local")
        )
        await prov.sync_in(handle, {"project/a.txt": b"hi"}, (), target_head_sha="0" * 40)

        # Valid /workspace/project cwd executes in the corresponding subdirectory.
        res_sub = await prov.exec(
            handle,
            [sys.executable, "-c", "import pathlib; pathlib.Path('out.txt').write_text('ok')"],
            cwd="/workspace/project",
            timeout_seconds=10,
        )
        assert res_sub.exit_code == 0
        diff = await prov.capture_diff(handle, {"project/a.txt": sha256_hex(b"hi")})
        assert {c.path for c in diff.changes} == {"project/out.txt"}

        # Unsupported cwd fails closed instead of silently running in /tmp.
        with pytest.raises(ValidationError) as cwd_exc:
            await prov.exec(handle, [sys.executable, "-c", "pass"], cwd="/etc", timeout_seconds=5)
        assert cwd_exc.value.code == "invalid_sandbox_cwd"

        # Background child inheriting stdout/stderr MUST NOT cause parent exit to time out!
        pid_file = prov.tmp_path_for("sbx_1") / "bg.pid"
        script = (
            "import subprocess, sys, pathlib; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
            "print('PARENT_DONE')"
        )
        t0 = time.monotonic()
        res_bg = await prov.exec(handle, [sys.executable, "-c", script], timeout_seconds=10)
        elapsed = time.monotonic() - t0
        assert res_bg.exit_code == 0
        assert res_bg.timed_out is False
        assert "PARENT_DONE" in res_bg.stdout
        assert elapsed < 3.0, f"Parent exit stalled waiting on child pipe EOF ({elapsed:.2f}s)"
        bg_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # Give OS a short moment to finalize SIGKILL reaping.
        alive = True
        for _ in range(20):
            try:
                os.kill(bg_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        assert not alive, f"Background child PID {bg_pid} survived sandbox exec exit!"
        await prov.destroy("sbx_1")

    asyncio.run(_run())


def test_sandbox_fs_dir_symlink_descendants_backslash_brackets_gitignore_caps_and_file_replacement(
    tmp_path: pathlib.Path,
) -> None:
    """Verify dir-symlink deletion guard, backslashes, `[]]` globs, ignore caps, & file replace."""
    # 1. Symlinks (dir or file, in-workspace & escaping) must preserve exact & child baselines!
    ws = tmp_path / "ws_sym"
    (ws / "real_dir").mkdir(parents=True)
    (ws / "real_dir" / "other.txt").write_bytes(b"ok")
    (ws / "link_in").symlink_to(ws / "real_dir")
    (ws / "link_out").symlink_to(tmp_path)
    (ws / "file_link_in").symlink_to(ws / "real_dir" / "other.txt")
    (ws / "file_link_out").symlink_to(tmp_path / "outside.txt")
    diff_sym = capture_workspace_diff_from_dir(
        ws,
        baseline_files={
            "link_in": sha256_hex(b"orig-exact-file"),
            "link_in/file.txt": sha256_hex(b"orig1"),
            "link_out": sha256_hex(b"orig-exact-out"),
            "link_out/secret.txt": sha256_hex(b"orig2"),
            "file_link_in/important.txt": sha256_hex(b"orig3"),
            "file_link_out/secret2.txt": sha256_hex(b"orig4"),
            "real_dir/other.txt": sha256_hex(b"ok"),
        },
    )
    assert diff_sym.changes == ()
    assert diff_sym.rejected_paths == ("file_link_out", "link_out")

    # 2. Backslash-containing filename is rejected cleanly instead of added to FileChange!
    ws_bs = tmp_path / "ws_bs"
    ws_bs.mkdir()
    (ws_bs / r"bad\name.txt").write_bytes(b"oops")
    (ws_bs / "good.txt").write_bytes(b"ok")
    diff_bs = capture_workspace_diff_from_dir(ws_bs, baseline_files={})
    assert {c.path for c in diff_bs.changes} == {"good.txt"}
    assert r"bad\name.txt" in diff_bs.rejected_paths

    # 3. Literal closing brackets and Git backslash escapes in `.gitignore` work cleanly!
    ws_br = tmp_path / "ws_br"
    ws_br.mkdir()
    (ws_br / ".gitignore").write_text(
        "[]].txt\n"
        "[!]].log\n"
        "\\#private.txt\n"
        "\\!important.txt\n"
        "\\*literal.txt\n"
        "foo\\ bar.txt\n"
        "trailing\\ \n"
        "[a\\-z].cfg\n"
        "\\#neg*\n"
        "!\\#negkeep.txt\n"
        "foo/**\n"
        "!foo/keep.txt\n"
        "[[:digit:]].num\n"
        "[^[:digit:]].alpha\n",
        encoding="utf-8",
    )
    (ws_br / "foo").mkdir()
    (ws_br / "foo" / "drop.txt").write_bytes(b"ignored-foo-child")
    (ws_br / "foo" / "keep.txt").write_bytes(b"kept-foo-negation")
    (ws_br / "1.num").write_bytes(b"ignored-digit")
    (ws_br / "a.num").write_bytes(b"kept-non-digit")
    (ws_br / "x.alpha").write_bytes(b"ignored-neg-digit")
    (ws_br / "9.alpha").write_bytes(b"kept-digit")
    (ws_br / "].txt").write_bytes(b"ignored-bracket")
    (ws_br / "a.txt").write_bytes(b"kept-txt")
    (ws_br / "a.log").write_bytes(b"ignored-neg-bracket")
    (ws_br / "].log").write_bytes(b"kept-neg-bracket")
    (ws_br / "#private.txt").write_bytes(b"ignored-hash")
    (ws_br / "!important.txt").write_bytes(b"ignored-bang")
    (ws_br / "*literal.txt").write_bytes(b"ignored-star")
    (ws_br / "xliteral.txt").write_bytes(b"kept-non-star")
    (ws_br / "foo bar.txt").write_bytes(b"ignored-space")
    (ws_br / "trailing ").write_bytes(b"ignored-trailing-space")
    (ws_br / "trailing").write_bytes(b"kept-no-trailing-space")
    (ws_br / "-.cfg").write_bytes(b"ignored-escaped-dash")
    (ws_br / "b.cfg").write_bytes(b"kept-not-in-range")
    (ws_br / "#negdrop.txt").write_bytes(b"ignored-neg-drop")
    (ws_br / "#negkeep.txt").write_bytes(b"kept-negated-hash")
    diff_br = capture_workspace_diff_from_dir(ws_br, baseline_files={})
    paths_br = {c.path for c in diff_br.changes}
    for ignored_path in (
        "].txt",
        "a.log",
        "#private.txt",
        "!important.txt",
        "*literal.txt",
        "foo bar.txt",
        "trailing ",
        "-.cfg",
        "#negdrop.txt",
        "foo/drop.txt",
        "1.num",
        "x.alpha",
    ):
        assert ignored_path not in paths_br
    assert {
        "a.txt",
        "].log",
        "xliteral.txt",
        "trailing",
        "b.cfg",
        "#negkeep.txt",
        "foo/keep.txt",
        "a.num",
        "9.alpha",
    } <= paths_br

    # 4. Oversized (>64 KiB) or >1024-line `.gitignore` aborts capture explicitly!
    ws_big = tmp_path / "ws_big"
    ws_big.mkdir()
    (ws_big / ".gitignore").write_text(
        "*.log\n" + ("# " + "x" * 100 + "\n") * 700, encoding="utf-8"
    )
    with pytest.raises(PayloadTooLargeError) as exc_bytes:
        capture_workspace_diff_from_dir(ws_big, baseline_files={})
    assert exc_bytes.value.code == "sandbox_gitignore_too_large"

    ws_lines = tmp_path / "ws_lines"
    ws_lines.mkdir()
    (ws_lines / ".gitignore").write_text("*.tmp\n" * 1025, encoding="utf-8")
    with pytest.raises(PayloadTooLargeError) as exc_lines:
        capture_workspace_diff_from_dir(ws_lines, baseline_files={})
    assert exc_lines.value.code == "sandbox_gitignore_too_many_lines"

    # 4b. Unreadable (mode-000) or non-regular (symlink) `.gitignore` fails capture closed!
    ws_sym_gi = tmp_path / "ws_sym_gi"
    ws_sym_gi.mkdir()
    (ws_sym_gi / "rules.txt").write_text("*.log\n", encoding="utf-8")
    (ws_sym_gi / ".gitignore").symlink_to(ws_sym_gi / "rules.txt")
    (ws_sym_gi / "secret.log").write_bytes(b"excluded")
    with pytest.raises(ServiceUnavailableError) as exc_sym_gi:
        capture_workspace_diff_from_dir(ws_sym_gi, baseline_files={})
    assert exc_sym_gi.value.code == "sandbox_gitignore_unreadable"

    if os.geteuid() != 0:
        ws_unreadable_gi = tmp_path / "ws_unreadable_gi"
        ws_unreadable_gi.mkdir()
        gi_file = ws_unreadable_gi / ".gitignore"
        gi_file.write_text("*.log\n", encoding="utf-8")
        (ws_unreadable_gi / "secret.log").write_bytes(b"excluded")
        gi_file.chmod(0o000)
        try:
            with pytest.raises(ServiceUnavailableError) as exc_unr_gi:
                capture_workspace_diff_from_dir(ws_unreadable_gi, baseline_files={})
            assert exc_unr_gi.value.code == "sandbox_gitignore_unreadable"
        finally:
            gi_file.chmod(0o644)

    # 5. Incremental sync deleting `a/b.txt` when `a` is already a file succeeds cleanly!
    ws_sync = tmp_path / "ws_sync"
    ws_sync.mkdir()
    (ws_sync / "a").write_bytes(b"already-a-file")
    synced_modes: dict[str, int] = {"a/b.txt": 0o644}
    sync_workspace_tree_files(
        ws_sync,
        synced_modes,
        files={"a": b"updated-file"},
        deleted_paths=("a/b.txt",),
    )
    assert (ws_sync / "a").read_bytes() == b"updated-file"
    assert "a/b.txt" not in synced_modes
    assert synced_modes["a"] == 0o644
