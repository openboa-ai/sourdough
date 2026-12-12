"""Contract tests for `SandboxProvider` (CBSE, hardlinks, symlinks, blobs, billing, reap)."""

from __future__ import annotations

import asyncio
import os
import sys
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.errors import ValidationError
from sourdough.foundation.ports import BlobMount, SandboxHandle, SandboxSpec
from sourdough.foundation.types import CancellationToken, sha256_hex
from tests.fakes.sandbox import InProcessSandboxProvider

if TYPE_CHECKING:
    import pathlib


def test_sandbox_provider_cbse_blob_bridge_billing_and_orphan_reap(
    tmp_path: pathlib.Path,
) -> None:
    """Verify `.git`-free sync, CBSE/symlink/hardlink rejection, `/blobs` bridge, and reap."""

    async def _run() -> None:
        prov = InProcessSandboxProvider(tmp_path / "sbx")
        spec = SandboxSpec(image="sourdough-sandbox:local", max_vcpu=4, max_memory_bytes=4 << 30)
        assert prov.profile_billing_factor(spec) == Decimal("2.00")

        handle = await prov.create("sbx_1", "cmp_1", "ses_1", spec)
        await prov.sync_in(
            handle,
            files={"src/hello.py": b"print('hi')\n", ".gitignore": b"*.log\n"},
            deleted_paths=(),
            target_head_sha="a" * 40,
            readonly_blobs=(BlobMount(blob_id="blb_data", data=b"dataset-rows"),),
        )

        # Execute command reading mounted /blobs and writing to /workspace + /tmp.
        script = (
            "import os, pathlib; "
            "ws = pathlib.Path(os.environ['SOURDOUGH_WORKSPACE']); "
            "blb = pathlib.Path(os.environ['SOURDOUGH_BLOBS']); "
            "tmp = pathlib.Path(os.environ['SOURDOUGH_TMP']); "
            "data = (blb / 'blb_data').read_text(); "
            "(ws / 'src/out.txt').write_text('read:' + data); "
            "(ws / 'debug.log').write_text('ignored'); "
            "(ws / '.gitattributes').write_text('* text=auto'); "
            "(tmp / 'report.csv').write_text('a,b\\n1,2\\n'); "
            "print('ok')"
        )
        res = await prov.exec(handle, [sys.executable, "-c", script])
        assert res.exit_code == 0
        assert res.stdout.strip() == "ok"
        assert res.billed_compute_seconds > Decimal(0)

        # Plant an escaping symlink and a hardlink to verify CBSE fails closed on both!
        ws = prov.workspace_path("sbx_1")
        outside = tmp_path / "secret_host_file.txt"
        outside.write_text("host-secret", encoding="utf-8")
        (ws / "escape_link").symlink_to(outside)
        (ws / "orig.txt").write_text("one", encoding="utf-8")
        os.link(ws / "orig.txt", ws / "hardlinked.txt")

        baseline = {
            "src/hello.py": sha256_hex(b"print('hi')\n"),
            ".gitignore": sha256_hex(b"*.log\n"),
        }
        diff = await prov.capture_diff(handle, baseline)
        changed_paths = {c.path for c in diff.changes}
        assert changed_paths == {"src/out.txt"}  # debug.log ignored; hardlinks & links excluded!
        assert ".gitattributes" in diff.rejected_paths
        assert "escape_link" in diff.rejected_paths
        assert "hardlinked.txt" in diff.rejected_paths

        # Export regular file from /tmp cleanly; reject traversal!
        exported = await prov.export_blobs(handle, ["/tmp/report.csv"])
        assert len(exported) == 1
        assert exported[0].data == b"a,b\n1,2\n"
        with pytest.raises(ValidationError):
            await prov.export_blobs(handle, ["/etc/passwd"])

        # Orphan reaping honors min_age_seconds grace window!
        assert await prov.reap_orphans(min_age_seconds=60, is_active_fn=lambda _id: False) == 0
        assert await prov.reap_orphans(min_age_seconds=0, is_active_fn=lambda _id: False) == 1
        assert "sbx_1" in prov.destroyed_ids

    asyncio.run(_run())


def test_local_oci_sandbox_bounds_subprocess_output_while_draining() -> None:
    """Incrementally draining large stdout/stderr retains at most `max_output_bytes` in RAM."""
    from sourdough.adapters.sandbox_fs import _drain_process_bounded

    async def _run() -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(b'A' * 500000); "
            "sys.stderr.buffer.write(b'B' * 500000)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b, timed_out, cancelled = await _drain_process_bounded(
            proc,
            timeout_seconds=10.0,
            max_output_bytes=1024,
        )
        assert timed_out is False
        assert cancelled is False
        assert proc.returncode == 0
        assert len(out_b) == 1024
        assert len(err_b) == 1024
        assert out_b == b"A" * 1024
        assert err_b == b"B" * 1024

    asyncio.run(_run())


def test_local_oci_sandbox_resyncs_readonly_input_blobs(tmp_path: pathlib.Path) -> None:
    """Re-syncing the same read-only input blob into a reused OCI sandbox must not raise EACCES."""
    from sourdough.adapters.sandbox_local import LocalOciSandboxProvider

    async def _run() -> None:
        prov = LocalOciSandboxProvider(
            work_root=tmp_path / "oci_resync",
            runtime_bin=sys.executable,
            isolation_mode="local_oci",
            require_hard_disk_quota=False,
        )
        spec = SandboxSpec(image="sourdough-sandbox:local")
        handle = await prov.create("sbx_resync", "cmp_1", "ses_1", spec)
        await prov.sync_in(
            handle,
            files={"README.md": b"v1\n"},
            deleted_paths=(),
            target_head_sha="a" * 40,
            readonly_blobs=(BlobMount(blob_id="blb_shared", data=b"first-payload"),),
        )
        # Re-syncing the exact same read-only blob on a subsequent sandbox_exec must succeed!
        await prov.sync_in(
            handle,
            files={"README.md": b"v2\n"},
            deleted_paths=(),
            target_head_sha="b" * 40,
            readonly_blobs=(BlobMount(blob_id="blb_shared", data=b"updated-payload"),),
        )
        bpath = tmp_path / "oci_resync" / "sbx_resync" / "blobs" / "blb_shared"
        assert bpath.read_bytes() == b"updated-payload"
        assert (bpath.stat().st_mode & 0o777) == 0o444
        await prov.destroy("sbx_resync")
        assert not (tmp_path / "oci_resync" / "sbx_resync").exists()

    asyncio.run(_run())


def test_local_oci_sandbox_image_validation_option_terminator_and_daemon_kill(
    tmp_path: pathlib.Path,
) -> None:
    """Verify option-like image rejection, production digest pinning, `--`, and daemon teardown."""
    import json

    from sourdough.adapters.sandbox_local import LocalOciSandboxProvider
    from sourdough.foundation.types import CancellationToken

    log_file = tmp_path / "docker_calls.jsonl"
    fake_docker = tmp_path / "fake_docker.py"
    fake_docker.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys, time\n"
        f"log = pathlib.Path({str(log_file)!r})\n"
        "with log.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'run':\n"
        "    time.sleep(30)\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    pinned_img = f"ghcr.io/openboa-ai/sourdough-sandbox@sha256:{'a' * 64}"

    async def _run() -> None:
        prov = LocalOciSandboxProvider(
            work_root=tmp_path / "oci_sec",
            runtime_bin=str(fake_docker),
            isolation_mode="local_oci",
            require_hard_disk_quota=False,
            require_digest_pinned_image=True,
        )
        # 1. Reject option-like image AND non-digest production override BEFORE invoking runtime!
        with pytest.raises(ValidationError):
            await prov.create("sbx_bad1", "cmp_1", "ses_1", SandboxSpec(image="--volume=/:/host"))
        with pytest.raises(ValidationError):
            await prov.create("sbx_bad2", "cmp_1", "ses_1", SandboxSpec(image="ubuntu:24.04"))
        assert not log_file.exists()

        # 2. Valid digest-pinned image launches with `--name=...` and `--` before image,
        #    and timeout kills, force-removes, and waits on the daemon container BEFORE returning!
        handle = await prov.create("sbx_ok", "cmp_1", "ses_1", SandboxSpec(image=pinned_img))
        res_to = await prov.exec(handle, ["echo", "hi"], timeout_seconds=1)
        assert res_to.timed_out is True

        calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
        run_cmd = calls[0]
        assert run_cmd[0] == "run"
        name_flags = [arg for arg in run_cmd if arg.startswith("--name=sd-")]
        assert len(name_flags) == 1
        cname = name_flags[0].split("=", 1)[1]
        sep_idx = run_cmd.index("--")
        assert "--entrypoint=echo" in run_cmd[:sep_idx]
        assert run_cmd[sep_idx + 1] == pinned_img
        assert run_cmd[sep_idx + 2 :] == ["hi"]
        assert res_to.billed_compute_seconds <= Decimal("1.000")
        assert ["kill", cname] in calls
        assert ["rm", "-f", cname] in calls

        # 3. Cooperative cancellation (e.g. Company Pause) ALSO terminates daemon container!
        log_file.unlink()
        tok = CancellationToken()

        async def _cancel_soon() -> None:
            await asyncio.sleep(0.15)
            tok.cancel("company_paused")

        canceller = asyncio.create_task(_cancel_soon())
        res_cancel = await prov.exec(handle, ["sleep", "60"], timeout_seconds=30, cancel_token=tok)
        await canceller
        assert res_cancel.cancelled is True
        cancel_calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
        cname2 = next(a for a in cancel_calls[0] if a.startswith("--name=sd-")).split("=", 1)[1]
        assert ["kill", cname2] in cancel_calls
        assert ["rm", "-f", cname2] in cancel_calls
        await prov.destroy("sbx_ok")

    asyncio.run(_run())


def test_sandbox_capture_diff_detects_executable_bit_only_changes(
    tmp_path: pathlib.Path,
) -> None:
    """Mode-only `chmod +x` and `chmod -x` changes MUST emit FileChange even when bytes match."""
    from sourdough.adapters.sandbox_fs import capture_workspace_diff_from_dir

    async def _run() -> None:
        # 1. Direct helper: 0644 -> 0755 with unchanged content emits executable=True!
        ws_dir = tmp_path / "direct_ws"
        (ws_dir / "bin").mkdir(parents=True, exist_ok=True)
        script_bytes = b"#!/bin/sh\necho ok\n"
        script_path = ws_dir / "bin/run.sh"
        script_path.write_bytes(script_bytes)
        script_path.chmod(0o755)
        baseline = {"bin/run.sh": sha256_hex(script_bytes)}

        # Default baseline_modes (0644) detects 0644 -> 0755:
        diff_default = capture_workspace_diff_from_dir(ws_dir, baseline)
        assert len(diff_default.changes) == 1
        assert diff_default.changes[0].path == "bin/run.sh"
        assert diff_default.changes[0].executable is True

        # Explicit 0o100755 baseline sees no spurious change when still 0755:
        diff_same = capture_workspace_diff_from_dir(
            ws_dir, baseline, baseline_modes={"bin/run.sh": 0o100755}
        )
        assert diff_same.changes == ()

        # Explicit 0o100755 baseline detects 0755 -> 0644 (`chmod -x`):
        script_path.chmod(0o644)
        diff_unexec = capture_workspace_diff_from_dir(
            ws_dir, baseline, baseline_modes={"bin/run.sh": 0o100755}
        )
        assert len(diff_unexec.changes) == 1
        assert diff_unexec.changes[0].path == "bin/run.sh"
        assert diff_unexec.changes[0].executable is False

        # 2. Provider sync_in + capture_diff tracks synced_modes cleanly in both directions!
        prov = InProcessSandboxProvider(tmp_path / "sbx_modes")
        spec = SandboxSpec(image="sourdough-sandbox:local")
        handle = await prov.create("sbx_m1", "cmp_1", "ses_1", spec)
        await prov.sync_in(
            handle,
            files={"bin/run.sh": script_bytes},
            deleted_paths=(),
            target_head_sha="a" * 40,
            file_modes={"bin/run.sh": 0o100644},
        )
        ws_sbx = prov.workspace_path("sbx_m1")
        (ws_sbx / "bin/run.sh").chmod(0o755)
        wdiff_up = await prov.capture_diff(handle, baseline)
        assert len(wdiff_up.changes) == 1
        assert wdiff_up.changes[0].path == "bin/run.sh"
        assert wdiff_up.changes[0].executable is True

        await prov.sync_in(
            handle,
            files={"bin/run.sh": script_bytes},
            deleted_paths=(),
            target_head_sha="b" * 40,
            file_modes={"bin/run.sh": 0o100755},
        )
        assert (await prov.capture_diff(handle, baseline)).changes == ()
        (ws_sbx / "bin/run.sh").chmod(0o644)
        wdiff_down = await prov.capture_diff(handle, baseline)
        assert len(wdiff_down.changes) == 1
        assert wdiff_down.changes[0].executable is False
        await prov.destroy("sbx_m1")

    asyncio.run(_run())


@pytest.mark.asyncio
async def test_disk_watchdog_enforces_byte_and_inode_caps_off_loop(
    tmp_path: pathlib.Path,
) -> None:
    """Off-loop disk watchdog aborts on byte overflow, hardlink dedup, and 0-byte inode floods."""
    from sourdough.adapters.sandbox_local import (
        _scan_sandbox_disk_usage,
        _watch_sandbox_disk_ceiling,
    )

    ws = tmp_path / "ws"
    ws.mkdir()
    # Hardlinked file counts bytes once (not double-counted), yet still bounded by entry count.
    f1 = ws / "a.bin"
    f1.write_bytes(b"X" * 600)
    os.link(f1, ws / "a_hardlink.bin")
    used, entries, exceeded = _scan_sandbox_disk_usage((ws,), max_disk_bytes=1000, max_entries=10)
    assert used == 600
    assert entries == 2
    assert exceeded is False

    # Byte overflow triggers watchdog cancellation off-loop.
    (ws / "big.bin").write_bytes(b"Y" * 500)
    tok_bytes = CancellationToken()
    await _watch_sandbox_disk_ceiling(
        dirs=(ws,),
        max_disk_bytes=1000,
        token=tok_bytes,
        poll_interval_seconds=0.05,
    )
    assert tok_bytes.is_cancelled is True
    assert tok_bytes.reason == "sandbox_disk_quota_exceeded"

    # Zero-byte inode flood exceeding max_entries triggers immediate watchdog abort!
    flood = tmp_path / "flood"
    flood.mkdir()
    for i in range(15):
        (flood / f"empty_{i}").write_bytes(b"")
    tok_inodes = CancellationToken()
    await _watch_sandbox_disk_ceiling(
        dirs=(flood,),
        max_disk_bytes=10 * 1024 * 1024,
        token=tok_inodes,
        poll_interval_seconds=0.05,
        max_entries=10,
    )
    assert tok_inodes.is_cancelled is True
    assert tok_inodes.reason == "sandbox_disk_quota_exceeded"


@pytest.mark.asyncio
async def test_local_oci_restart_recovery_fresh_recreate_entrypoint_and_unconfirmed_teardown(
    tmp_path: pathlib.Path,
) -> None:
    """Verify `--entrypoint`, fresh recreate, restart orphan reaping, and unconfirmed teardown."""
    from sourdough.adapters.sandbox_local import (
        LocalOciSandboxProvider,
        _build_oci_run_command,
        _OciSandboxRecord,
        _PersistedSandboxMeta,
        _write_sandbox_meta,
    )
    from sourdough.foundation.errors import ServiceUnavailableError

    work_root = tmp_path / "oci_work"
    work_root.mkdir()
    spec = SandboxSpec(image="sourdough-sandbox:local")

    # 1. Direct argv overrides image ENTRYPOINT explicitly.
    dummy_root = work_root / "dummy"
    cmd = _build_oci_run_command(
        runtime_bin="docker",
        oci_runtime_flag=None,
        container_name="sd-test-1",
        rec=_OciSandboxRecord(
            SandboxHandle("sbx_1", "cmp_1", "ses_1", spec),
            dummy_root,
            dummy_root / "workspace",
            dummy_root / "blobs",
            dummy_root / "tmp",
        ),
        handle=SandboxHandle("sbx_1", "cmp_1", "ses_1", spec),
        argv=["python3", "-c", "print(1)"],
        cwd="/workspace",
        env_non_secret=None,
        require_digest_pinned_image=False,
    )
    assert "--entrypoint=python3" in cmd
    assert cmd[-3:] == ["sourdough-sandbox:local", "-c", "print(1)"]

    # 2. Fake CLI runtime binary that can succeed or fail container removal on demand.
    fail_flag = tmp_path / "fail_rm.flag"
    fake_rt = tmp_path / "fake-docker"
    fake_rt.write_text(
        "#!/bin/sh\n"
        f"if [ -f '{fail_flag}' ]; then echo 'daemon unavailable' >&2; exit 1; fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_rt.chmod(0o755)

    prov1 = LocalOciSandboxProvider(
        work_root=work_root,
        runtime_bin=str(fake_rt),
        isolation_mode="local_oci",
        require_hard_disk_quota=False,
        require_digest_pinned_image=False,
    )
    h1 = await prov1.create("sbx_recreate", "cmp_a", "ses_1", spec)
    (work_root / "sbx_recreate" / "workspace" / "stale.txt").write_text("old", encoding="utf-8")
    # Re-creating with same ID cleans stale files cleanly!
    await prov1.create("sbx_recreate", "cmp_a", "ses_2", spec)
    assert not (work_root / "sbx_recreate" / "workspace" / "stale.txt").exists()
    assert h1.sandbox_id == "sbx_recreate"

    # 3. Simulate provider restart: new provider instance reaps persisted orphan for cmp_a only!
    await prov1.create("sbx_other_co", "cmp_b", "ses_b", spec)
    prov2 = LocalOciSandboxProvider(
        work_root=work_root,
        runtime_bin=str(fake_rt),
        isolation_mode="local_oci",
        require_hard_disk_quota=False,
        require_digest_pinned_image=False,
    )
    # Unconfirmed container teardown retains metadata and fails destroy()!
    _write_sandbox_meta(
        work_root / "sbx_recreate",
        _PersistedSandboxMeta(
            sandbox_id="sbx_recreate",
            company_id="cmp_a",
            session_id="ses_2",
            created_at_epoch=1.0,
            containers=("sd-stuck-1",),
        ),
    )
    fail_flag.write_text("1", encoding="utf-8")
    with pytest.raises(ServiceUnavailableError) as td_exc:
        await prov2.destroy("sbx_recreate")
    assert td_exc.value.code == "sandbox_teardown_unconfirmed"
    assert (work_root / "sbx_recreate").exists()

    # Once daemon recovers, restart reap_orphans reaps cmp_a's orphan while sparing cmp_b!
    fail_flag.unlink()
    reaped = await prov2.reap_orphans(
        min_age_seconds=0,
        is_active_fn=lambda _sid: False,
        company_id="cmp_a",
    )
    assert reaped == 1
    assert not (work_root / "sbx_recreate").exists()
    assert (work_root / "sbx_other_co").exists()
    await prov2.destroy("sbx_other_co")


@pytest.mark.asyncio
async def test_local_oci_container_name_uniqueness_user_mapping_and_mandatory_meta_persist(
    tmp_path: pathlib.Path,
) -> None:
    """Verify unique container IDs, UID mapping / mount permissions, and pre-launch meta guard."""
    import os
    import stat

    from sourdough.adapters.sandbox_local import (
        LocalOciSandboxProvider,
        _build_oci_run_command,
        _make_container_name,
        _make_workspace_tree_sandbox_writable,
        _OciSandboxRecord,
    )
    from sourdough.foundation.errors import ServiceUnavailableError

    # 1. Rapid container names within the same millisecond preserve UUIDv7 uniqueness and <= 63B!
    names = [_make_container_name("sbx_same_ms_id") for _ in range(32)]
    assert len(set(names)) == 32
    assert all(len(n) <= 63 for n in names)

    # 2. Non-root hosts pass `--user=<uid>:<gid>` matching bind mounts; root-host fallback grants
    #    container UID write access while preserving executable bit semantics!
    work_root = tmp_path / "sbx"
    work_root.mkdir()
    spec = SandboxSpec(image="sourdough-sandbox:local")
    dummy_root = work_root / "dummy"
    cmd_nonroot = _build_oci_run_command(
        runtime_bin="docker",
        oci_runtime_flag=None,
        container_name="sd-uid-1",
        rec=_OciSandboxRecord(
            SandboxHandle("sbx_u", "cmp_1", "ses_1", spec),
            dummy_root,
            dummy_root / "workspace",
            dummy_root / "blobs",
            dummy_root / "tmp",
        ),
        handle=SandboxHandle("sbx_u", "cmp_1", "ses_1", spec),
        argv=["/bin/sh", "-c", "true"],
        cwd="/workspace",
        env_non_secret=None,
        require_digest_pinned_image=False,
        container_user="10001:10001",
    )
    assert "--user=10001:10001" in cmd_nonroot
    assert "--log-driver=none" in cmd_nonroot
    if os.geteuid() > 0:
        cmd_default = _build_oci_run_command(
            runtime_bin="docker",
            oci_runtime_flag=None,
            container_name="sd-uid-2",
            rec=_OciSandboxRecord(
                SandboxHandle("sbx_u", "cmp_1", "ses_1", spec),
                dummy_root,
                dummy_root / "workspace",
                dummy_root / "blobs",
                dummy_root / "tmp",
            ),
            handle=SandboxHandle("sbx_u", "cmp_1", "ses_1", spec),
            argv=["/bin/sh", "-c", "true"],
            cwd="/workspace",
            env_non_secret=None,
            require_digest_pinned_image=False,
        )
        assert f"--user={os.geteuid()}:{os.getegid()}" in cmd_default
        assert "--log-driver=none" in cmd_default

    ws_fallback = tmp_path / "ws_fb"
    (ws_fallback / "nested").mkdir(parents=True)
    (ws_fallback / "nested" / "app.py").write_bytes(b"print(1)\n")
    (ws_fallback / "nested" / "run.sh").write_bytes(b"#!/bin/sh\n")
    _make_workspace_tree_sandbox_writable(
        ws_fallback,
        {"nested/app.py": b"print(1)\n", "nested/run.sh": b"#!/bin/sh\n"},
        {"nested/app.py": 0o644, "nested/run.sh": 0o755},
    )
    assert stat.S_IMODE(ws_fallback.stat().st_mode) == 0o777
    assert stat.S_IMODE((ws_fallback / "nested").stat().st_mode) == 0o777
    assert stat.S_IMODE((ws_fallback / "nested" / "app.py").stat().st_mode) == 0o666
    assert stat.S_IMODE((ws_fallback / "nested" / "run.sh").stat().st_mode) == 0o777

    # 3. Failed pre-launch metadata persistence aborts exec() before spawning the runtime!
    ran_flag = tmp_path / "spawned.flag"
    fake_rt = tmp_path / "fake-docker"
    fake_rt.write_text(
        f"#!/bin/sh\ntouch '{ran_flag}'\nexit 0\n",
        encoding="utf-8",
    )
    fake_rt.chmod(0o755)
    prov = LocalOciSandboxProvider(
        work_root=work_root,
        runtime_bin=str(fake_rt),
        isolation_mode="local_oci",
        require_hard_disk_quota=False,
        require_digest_pinned_image=False,
    )
    handle = await prov.create("sbx_meta_fail", "cmp_a", "ses_1", spec)
    sbx_root = work_root / "sbx_meta_fail"
    if os.geteuid() != 0:
        sbx_root.chmod(0o500)
        try:
            with pytest.raises(ServiceUnavailableError) as meta_exc:
                await prov.exec(handle, ["echo", "nope"])
            assert meta_exc.value.code == "sandbox_metadata_persist_failed"
            assert not ran_flag.exists()
            assert prov._sandboxes["sbx_meta_fail"].active_container_names == set()
        finally:
            sbx_root.chmod(0o700)
    await prov.destroy("sbx_meta_fail")


@pytest.mark.asyncio
async def test_local_oci_missing_binary_abnormal_cli_exit_xfs_collision_and_incremental_scan(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify fail-closed teardown, SIGKILL cleanup, XFS ID probing, and incremental scan."""
    import hashlib
    import json
    import subprocess

    import sourdough.adapters.sandbox_local as sandbox_local_mod
    from sourdough.adapters.sandbox_local import (
        _XFS_PROJ_ID_BASE,
        _XFS_PROJ_ID_SPAN,
        LocalOciSandboxProvider,
        XfsProjectQuotaEnforcer,
        _is_container_absent_stderr,
        _read_sandbox_meta,
        _scan_sandbox_disk_usage,
    )

    # 1. Missing runtime binary (`OSError: [Errno 2] No such file or directory`) MUST NOT count as
    #    confirmed container absence; only real OCI non-zero absent errors return True!
    assert (
        _is_container_absent_stderr(None, "[errno 2] no such file or directory: 'docker'") is False
    )
    assert _is_container_absent_stderr(127, "sh: docker: command not found") is False
    assert (
        _is_container_absent_stderr(1, "error response from daemon: no such container: sd-1")
        is True
    )
    assert _is_container_absent_stderr(1, "error: no such object: sd-1") is True

    # 1b. Root-owned host falls back to explicit non-root 65534:65534, chowns synced files,
    #     and _rmtree_force_writable removes unreadable 0o000 nested directories on Python 3.14!
    with monkeypatch.context() as mp_root:
        mp_root.setattr(os, "geteuid", lambda: 0)
        mp_root.setattr(os, "getegid", lambda: 0)
        assert sandbox_local_mod._resolve_container_user() == "65534:65534"

    chowned: list[tuple[str, int, int, bool]] = []

    def _fake_chown(
        path: object,
        uid: int,
        gid: int,
        *,
        follow_symlinks: bool = True,
    ) -> None:
        chowned.append((str(path), uid, gid, follow_symlinks))

    ws_owned = tmp_path / "ws_owned"
    (ws_owned / "bin").mkdir(parents=True)
    (ws_owned / "bin" / "go.sh").write_bytes(b"#!/bin/sh\n")
    with monkeypatch.context() as mp_chown:
        mp_chown.setattr(os, "chown", _fake_chown)
        sandbox_local_mod._make_workspace_tree_sandbox_writable(
            ws_owned,
            {"bin/go.sh": b"#!/bin/sh\n"},
            {"bin/go.sh": 0o755},
        )
    assert any(
        p.endswith("bin/go.sh") and uid == 65534 and gid == 65534 and not fl
        for p, uid, gid, fl in chowned
    )
    assert (ws_owned / "bin" / "go.sh").stat().st_mode & 0o777 == 0o755

    locked_tree = tmp_path / "locked_tree"
    nested = locked_tree / "sub"
    nested.mkdir(parents=True)
    (nested / "secret.txt").write_text("x", encoding="utf-8")
    (nested / "secret.txt").chmod(0o400)
    nested.chmod(0o000)
    sandbox_local_mod._rmtree_force_writable(locked_tree)
    assert not locked_tree.exists()

    prov_missing = LocalOciSandboxProvider(
        work_root=tmp_path / "missing_rt",
        runtime_bin=str(tmp_path / "does-not-exist-docker"),
        isolation_mode="local_oci",
        require_hard_disk_quota=False,
    )
    assert await prov_missing._terminate_container("sd-still-running") is False

    # 2. Abnormal CLI death (`SIGKILL` -> negative returncode) MUST still attempt container cleanup
    #    and persist the container ID when removal fails!
    log_path = tmp_path / "sigkill_calls.jsonl"
    fail_cleanup = tmp_path / "fail_cleanup.flag"
    fake_rt = tmp_path / "fake_sigkill_docker.py"
    fake_rt.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, signal, sys\n"
        f"log = pathlib.Path({str(log_path)!r})\n"
        "with log.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'run':\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
        f"if pathlib.Path({str(fail_cleanup)!r}).exists():\n"
        "    sys.stderr.write('daemon unavailable\\n')\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_rt.chmod(0o755)
    fail_cleanup.write_text("1", encoding="utf-8")

    prov_sig = LocalOciSandboxProvider(
        work_root=tmp_path / "sigkill_work",
        runtime_bin=str(fake_rt),
        isolation_mode="local_oci",
        require_hard_disk_quota=False,
    )
    spec = SandboxSpec(image="sourdough-sandbox:local")
    handle = await prov_sig.create("sbx_sig", "cmp_1", "ses_1", spec)
    res_sig = await prov_sig.exec(handle, ["echo", "boom"], timeout_seconds=10)
    assert res_sig.exit_code < 0
    calls = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
    cname = next(a for a in calls[0] if a.startswith("--name=sd-")).split("=", 1)[1]
    assert ["kill", cname] in calls
    assert ["rm", "-f", cname] in calls
    meta = _read_sandbox_meta(tmp_path / "sigkill_work" / "sbx_sig")
    assert meta is not None
    assert cname in meta.containers
    fail_cleanup.unlink()
    await prov_sig.destroy("sbx_sig")

    # 3. XFS project quota allocation probes past both kernel-reported and registry-used IDs!
    xfs_parent = tmp_path / "xfs_work"
    sbx_dir = xfs_parent / "sbx_alpha"
    other_dir = xfs_parent / "sbx_other"
    sbx_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)
    root_str = str(sbx_dir.resolve())
    start_id = _XFS_PROJ_ID_BASE + (
        int.from_bytes(hashlib.sha256(root_str.encode("utf-8")).digest()[:4], "big")
        % _XFS_PROJ_ID_SPAN
    )
    next_id = _XFS_PROJ_ID_BASE + ((start_id - _XFS_PROJ_ID_BASE + 1) % _XFS_PROJ_ID_SPAN)
    expected_id = _XFS_PROJ_ID_BASE + ((start_id - _XFS_PROJ_ID_BASE + 2) % _XFS_PROJ_ID_SPAN)
    (xfs_parent / ".sourdough-xfs-projects.json").write_text(
        json.dumps({str(other_dir.resolve()): next_id}),
        encoding="utf-8",
    )
    recorded_cmds: list[list[str]] = []

    def _fake_run(
        cmd: list[str],
        **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        if "report -p -n -N" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"#{start_id} 0 1024 1024\n", stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sandbox_local_mod, "_find_xfs_project_quota_mount", lambda _p: "/mnt/xfs")
    monkeypatch.setattr(subprocess, "run", _fake_run)
    XfsProjectQuotaEnforcer().apply_quota(sbx_dir, 4096)
    apply_cmd = recorded_cmds[-1]
    assert f"project -s -p {root_str} {expected_id}" in apply_cmd
    assert f"limit -p bhard=4096 {expected_id}" in apply_cmd
    reg_saved = json.loads(
        (xfs_parent / ".sourdough-xfs-projects.json").read_text(encoding="utf-8")
    )
    assert reg_saved[root_str] == expected_id

    # 4. Incremental `os.scandir` scan short-circuits at `max_entries + 1` and honors cancel_check!
    big_dir = tmp_path / "many_files"
    big_dir.mkdir()
    for idx in range(40):
        (big_dir / f"f_{idx:02d}").write_bytes(b"")
    _bytes, counted, exceeded = _scan_sandbox_disk_usage(
        (big_dir,), max_disk_bytes=1024, max_entries=5
    )
    assert exceeded is True
    assert counted == 6

    ticks = 0

    def _cancel_after_two() -> bool:
        nonlocal ticks
        ticks += 1
        return ticks >= 3

    _bytes2, counted2, exceeded2 = _scan_sandbox_disk_usage(
        (big_dir,),
        max_disk_bytes=1024,
        max_entries=100,
        cancel_check=_cancel_after_two,
    )
    assert exceeded2 is False
    assert counted2 <= 2
