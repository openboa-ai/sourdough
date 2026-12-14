"""Real-substrate contract tests for L1 `boundary/containment.py`."""

from __future__ import annotations

import asyncio
import shutil
import sys
from typing import TYPE_CHECKING

import pytest

from sourdough.boundary.containment import HostOsSandboxProvider, OciSandboxProvider
from sourdough.kernel.errors import ForbiddenError, ValidationError

if TYPE_CHECKING:
    import pathlib


async def test_containment_host_sandbox_and_oci_argv(tmp_path: pathlib.Path) -> None:
    company_dir = tmp_path / "company"
    work_dir = company_dir / "clones" / "ses_1"
    company_dir.mkdir()
    work_dir.mkdir(parents=True)
    secret_file = company_dir / "vault.key"
    secret_file.write_text("SECRET_KEY_BYTES", encoding="utf-8")

    # HostOsSandboxProvider fails closed when ENV=production.
    with pytest.raises(ForbiddenError):
        HostOsSandboxProvider(company_dir=company_dir, is_production=True)

    # Local dev HostOsSandboxProvider executes commands in work_dir while blocking company_dir.
    provider = HostOsSandboxProvider(company_dir=company_dir, is_production=False)
    ok = await provider.run_airgapped_command(
        work_dir=work_dir,
        command=(sys.executable, "-c", "print('hello-sandbox')"),
        timeout_seconds=15,
    )
    assert ok.exit_code == 0
    assert "hello-sandbox" in ok.stdout

    # Reading AND writing <company_dir>/vault.key (even under /private/tmp) MUST fail!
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
    assert secret_file.read_text(encoding="utf-8") == "SECRET_KEY_BYTES"

    # Output above 128 KiB is bounded cleanly without OOM.
    big = await provider.run_airgapped_command(
        work_dir=work_dir,
        command=(sys.executable, "-c", "print('A' * 250000)"),
        timeout_seconds=15,
    )
    assert big.exit_code == 0
    assert "...[truncated]" in big.stdout

    # Cancellation cleanly terminates running subprocess instead of leaking.
    task = asyncio.create_task(
        provider.run_airgapped_command(
            work_dir=work_dir,
            command=(sys.executable, "-c", "import time; time.sleep(30)"),
            timeout_seconds=30,
        )
    )
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Ancestor/equal work_dir and linker-injection env vars are rejected fail-closed.
    with pytest.raises(ForbiddenError):
        provider.wrap_command(
            work_dir=company_dir, command=("true",), allow_network=False, writable=True
        )
    with pytest.raises(ForbiddenError):
        provider.wrap_command(
            work_dir=tmp_path, command=("true",), allow_network=False, writable=True
        )
    with pytest.raises(ValidationError):
        await provider.run_airgapped_command(
            work_dir=work_dir,
            command=("true",),
            timeout_seconds=5,
            env={"DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib"},
        )

    # Verify OciSandboxProvider hardened flags, non-root user, key-only -e, and network checks.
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
        assert "--user" in argv
        assert "65532:65532" in argv
        assert "--network" in argv
        assert "--read-only" in argv
        assert "--cap-drop=ALL" in argv
        assert "--security-opt=no-new-privileges" in argv
        assert "--mount" in argv
        assert "-e" in argv
        assert "SOURDOUGH_MCP_TOKEN" in argv
        assert all("super-secret-tok" not in arg for arg in argv)
