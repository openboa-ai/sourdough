"""Real-substrate contract tests for L1 `boundary/containment.py`."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
from typing import TYPE_CHECKING

import pytest

from sourdough.boundary.containment import (
    HostOsSandboxProvider,
    OciSandboxProvider,
    _clean_env,
    _exec_bounded,
)
from sourdough.kernel.errors import ForbiddenError, InvariantError, ValidationError

if TYPE_CHECKING:
    import pathlib


async def test_exec_bounded_preserves_timeout_diagnostics_and_handles_cancel(
    tmp_path: pathlib.Path,
) -> None:
    # Output above 128 KiB is bounded cleanly without OOM.
    big = await _exec_bounded(
        (sys.executable, "-c", "print('A' * 250000)"),
        cwd=tmp_path,
        env=_clean_env(None),
        timeout_seconds=15,
    )
    assert big.exit_code == 0
    assert "...[truncated]" in big.stdout

    # Timeout preserves flushed diagnostics collected before deadline.
    timed = await _exec_bounded(
        (sys.executable, "-c", "import time; print('before timeout', flush=True); time.sleep(30)"),
        cwd=tmp_path,
        env=_clean_env(None),
        timeout_seconds=1,
    )
    assert timed.timed_out is True
    assert timed.exit_code == -9
    assert "before timeout" in timed.stdout

    # Cancellation cleanly terminates running subprocess instead of leaking.
    task = asyncio.create_task(
        _exec_bounded(
            (sys.executable, "-c", "import time; time.sleep(30)"),
            cwd=tmp_path,
            env=_clean_env(None),
            timeout_seconds=30,
        )
    )
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_containment_host_sandbox_and_oci_argv(tmp_path: pathlib.Path) -> None:
    company_dir = tmp_path / "company"
    work_dir = company_dir / "clones" / "ses_1"
    company_dir.mkdir()
    work_dir.mkdir(parents=True)
    secret_file = company_dir / "vault.key"
    secret_file.write_text("SECRET_KEY_BYTES", encoding="utf-8")

    # HostOsSandboxProvider ALWAYS fails closed when ENV=production.
    with pytest.raises(ForbiddenError):
        HostOsSandboxProvider(company_dir=company_dir, is_production=True)

    has_host_sandbox = sys.platform == "darwin" or shutil.which("bwrap") is not None
    if has_host_sandbox:
        provider = HostOsSandboxProvider(company_dir=company_dir, is_production=False)
        ok = await provider.run_airgapped_command(
            work_dir=work_dir,
            command=(sys.executable, "-c", "print('hello-sandbox')"),
            timeout_seconds=15,
        )
        assert ok.exit_code == 0
        assert "hello-sandbox" in ok.stdout

        # Executables inside work_dir are permitted while <company_dir> stays denied.
        script = work_dir / "run_check.sh"
        script.write_text("#!/bin/sh\necho exec-ok\n", encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        exec_ok = await provider.run_airgapped_command(
            work_dir=work_dir, command=(str(script),), timeout_seconds=15
        )
        assert exec_ok.exit_code == 0
        assert "exec-ok" in exec_ok.stdout

        # Reading, writing, stat'ing <company_dir>/vault.key AND listing <company_dir> MUST fail!
        denied_r = await provider.run_airgapped_command(
            work_dir=work_dir,
            command=(sys.executable, "-c", f"open({str(secret_file)!r}).read()"),
            timeout_seconds=15,
        )
        assert denied_r.exit_code != 0
        denied_w = await provider.run_airgapped_command(
            work_dir=work_dir,
            command=(sys.executable, "-c", f"open({str(secret_file)!r}, 'w').write('pwn')"),
            timeout_seconds=15,
        )
        assert denied_w.exit_code != 0
        denied_stat = await provider.run_airgapped_command(
            work_dir=work_dir,
            command=(sys.executable, "-c", f"import os; os.stat({str(secret_file)!r})"),
            timeout_seconds=15,
        )
        assert denied_stat.exit_code != 0
        if sys.platform == "darwin":
            denied_ls = await provider.run_airgapped_command(
                work_dir=work_dir,
                command=(sys.executable, "-c", f"import os; os.listdir({str(company_dir)!r})"),
                timeout_seconds=15,
            )
            assert denied_ls.exit_code != 0
        # Ancestor metadata canonicalize inside work_dir succeeds on macOS & Linux.
        canon_ok = await provider.run_airgapped_command(
            work_dir=work_dir,
            command=(
                sys.executable,
                "-c",
                f"import pathlib; print(pathlib.Path({str(work_dir)!r}).resolve())",
            ),
            timeout_seconds=15,
        )
        assert canon_ok.exit_code == 0
        assert secret_file.read_text(encoding="utf-8") == "SECRET_KEY_BYTES"

        with pytest.raises(ForbiddenError):
            provider.wrap_command(
                work_dir=company_dir, command=("true",), allow_network=False, writable=True
            )
        with pytest.raises(ForbiddenError):
            provider.wrap_command(
                work_dir=tmp_path, command=("true",), allow_network=False, writable=True
            )
        rw_home = tmp_path / "ephemeral_rw"
        rw_home.mkdir()
        (rw_home / "seed.txt").write_text("seed-ok", encoding="utf-8")
        rw_wrapped = provider.wrap_command(
            work_dir=work_dir,
            command=(
                sys.executable,
                "-c",
                (
                    f"import pathlib; p=pathlib.Path({str(rw_home)!r}); "
                    "assert (p/'seed.txt').read_text()=='seed-ok'; "
                    "(p/'out.txt').write_text('rw-ok')"
                ),
            ),
            allow_network=False,
            writable=True,
            extra_rw_paths=(rw_home,),
        )
        rw_res = await _exec_bounded(
            rw_wrapped, cwd=work_dir, env=_clean_env(None), timeout_seconds=15
        )
        assert rw_res.exit_code == 0
        assert (rw_home / "out.txt").read_text(encoding="utf-8") == "rw-ok"
        with pytest.raises(ForbiddenError):
            provider.wrap_command(
                work_dir=work_dir,
                command=("true",),
                allow_network=False,
                writable=True,
                extra_rw_paths=(company_dir,),
            )
        with pytest.raises(ValidationError):
            await provider.run_airgapped_command(
                work_dir=work_dir,
                command=("true",),
                timeout_seconds=5,
                env={"DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib"},
            )
    else:
        # On Linux hosts without bwrap, HostOsSandboxProvider MUST fail closed (never fall back).
        with pytest.raises(InvariantError):
            HostOsSandboxProvider(company_dir=company_dir, is_production=False)

    # Verify OciSandboxProvider hardened flags, non-root UID, --log-driver=none, key-only -e.
    if shutil.which("docker"):
        for bad_user in ("0", "00", "0000:65532", "65532:00", "root", "65532:root"):
            with pytest.raises(ForbiddenError):
                OciSandboxProvider(company_id="cmp_test", user=bad_user)
        for bad_flag_user in ("-u", "-0:1000"):
            with pytest.raises(ValidationError):
                OciSandboxProvider(company_id="cmp_test", user=bad_flag_user)
        oci = OciSandboxProvider(company_id="cmp_test")
        with pytest.raises(ForbiddenError):
            oci.build_worker_argv(
                container_name="sd-test",
                clone_dir=work_dir,
                internal_network="host",
                command=("python3", "-c", "print(1)"),
                writable=False,
            )
        argv = oci.build_worker_argv(
            container_name="sd-test",
            clone_dir=work_dir,
            internal_network="none",
            command=("python3", "-c", "print(1)"),
            writable=False,
            env={"SOURDOUGH_MCP_TOKEN": "super-secret-tok"},
        )
        expected_user = (
            f"{os.getuid()}:{os.getgid()}"
            if (os.getuid() > 0 and os.getgid() > 0)
            else "65532:65532"
        )
        assert "--log-driver=none" in argv
        assert "--user" in argv
        assert expected_user in argv
        assert "--network" in argv
        assert "--read-only" in argv
        assert "--cap-drop=ALL" in argv
        assert "--security-opt=no-new-privileges" in argv
        assert "--mount" in argv
        assert "-e" in argv
        assert "SOURDOUGH_MCP_TOKEN" in argv
        assert all("super-secret-tok" not in arg for arg in argv)


async def test_oci_reap_orphans_fails_honestly_when_docker_errors(
    tmp_path: pathlib.Path,
) -> None:
    fake_docker = tmp_path / "fake-docker"
    fake_docker.write_text("#!/bin/sh\necho 'daemon unreachable' >&2\nexit 1\n", encoding="utf-8")
    fake_docker.chmod(0o755)
    oci = OciSandboxProvider(
        company_id="cmp_reap_err", image="sourdough-agent:test", docker_bin=str(fake_docker)
    )
    with pytest.raises(InvariantError, match="daemon unreachable"):
        await oci.reap_orphans()
