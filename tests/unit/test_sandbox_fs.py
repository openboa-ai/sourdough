"""Unit tests for CBSE sandbox filesystem diff capture, ignore rules, and process-group reaping."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.sandbox_fs import capture_workspace_diff_from_dir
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

        # Background child spawned by command MUST be reaped when exec returns!
        pid_file = prov.tmp_path_for("sbx_1") / "bg.pid"
        script = (
            "import subprocess, sys, pathlib; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))"
        )
        res_bg = await prov.exec(handle, [sys.executable, "-c", script], timeout_seconds=10)
        assert res_bg.exit_code == 0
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
