"""Tests for persistent per-agent computer homes (`1 Agent = 1 Computer`) and OCI mounts."""

from __future__ import annotations

import asyncio
import pathlib
import stat
import sys
from typing import TYPE_CHECKING

import pytest

from sourdough.company.company import create_agent, init_company
from sourdough.company.runtime import destroy_work_sandbox, sweep_terminal_sandboxes
from sourdough.company.work import create_work
from sourdough.domain.types import GuestPaths, SandboxLaunchSpec, WorkerRunSpec
from sourdough.platform.harnesses.registry import HarnessInvocation
from sourdough.platform.sandbox.oci import OciSandboxProvider
from sourdough.server import ServerConfig, SourdoughServer

if TYPE_CHECKING:
    from sourdough.platform.harnesses.usage import UsageAccumulator


class _ShellHomeDriver:
    """Deterministic Python test driver exercising real sandbox `$HOME` persistence."""

    @property
    def driver_id(self) -> str:
        return "shell_home"

    @property
    def default_provider(self) -> str | None:
        return None

    def prepare_invocation(self, spec: WorkerRunSpec, guest_paths: GuestPaths) -> HarnessInvocation:
        _ = guest_paths
        _, _, after = spec.prompt.partition("# PYCODE_BEGIN\n")
        code, _, _ = after.partition("\n# PYCODE_END")
        return HarnessInvocation(
            command=(sys.executable, "-c", code),
            env=(("SOURDOUGH_MCP_TOKEN", spec.mcp_token),),
            stdin_payload=b"",
        )

    def parse_output_line(self, line: str, acc: UsageAccumulator) -> None:
        if line.strip():
            acc.last_summary = line.strip()[:500]


@pytest.mark.asyncio
async def test_persistent_agent_home_isolation_and_sweep_preservation(
    tmp_path: pathlib.Path,
) -> None:
    """Agent home persists across works, isolates peers, and survives terminal work sweeps."""
    cfg = ServerConfig(
        company_dir=tmp_path / "co",
        control_port=0,
        worker_port=0,
        sandbox="host",
        poll_interval_seconds=0.05,
    )
    server = SourdoughServer(cfg)
    server.worker.registry.register(_ShellHomeDriver())
    try:
        await server.start()
        rt = server.runtime
        await init_company(rt, name="HomeCo")
        agent_a = create_agent(
            rt, slug="alpha", name="Alpha", mandate="Build", harness="shell_home", model="m"
        )
        agent_b = create_agent(
            rt, slug="beta", name="Beta", mandate="Verify", harness="shell_home", model="m"
        )

        w1 = create_work(
            rt,
            title="Write tool to persistent home",
            instructions=(
                "# PYCODE_BEGIN\n"
                "import os, pathlib\n"
                "home = pathlib.Path(os.environ['HOME'])\n"
                "(home / 'agent_state.txt').write_text('alpha-persisted', encoding='utf-8')\n"
                "print('written')\n"
                "# PYCODE_END"
            ),
            agent_id=agent_a.agent_id,
        )
        for _ in range(100):
            row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (w1.work_id,))
            if row and str(row["status"]) in {"done", "failed"}:
                break
            await asyncio.sleep(0.05)

        await sweep_terminal_sandboxes(rt)
        await destroy_work_sandbox(rt, "agents")
        home_a = rt.sandboxes_dir / "agents" / agent_a.agent_id / "home"
        assert (home_a / "agent_state.txt").read_text(encoding="utf-8") == "alpha-persisted"

        w2 = create_work(
            rt,
            title="Read persisted home",
            instructions=(
                "# PYCODE_BEGIN\n"
                "import os, pathlib\n"
                "print((pathlib.Path(os.environ['HOME']) / 'agent_state.txt').read_text())\n"
                "# PYCODE_END"
            ),
            agent_id=agent_a.agent_id,
        )
        peer_file = str((home_a / "agent_state.txt").resolve())
        w3 = create_work(
            rt,
            title="Verify peer isolation",
            instructions=(
                "# PYCODE_BEGIN\n"
                "import os, pathlib\n"
                "p = pathlib.Path(os.environ['HOME']) / 'agent_state.txt'\n"
                f"peer = pathlib.Path({peer_file!r})\n"
                "peer_denied = False\n"
                "try:\n"
                "    peer.read_text()\n"
                "except OSError:\n"
                "    peer_denied = True\n"
                "print(f'exists={p.exists()} peer_denied={peer_denied}')\n"
                "# PYCODE_END"
            ),
            agent_id=agent_b.agent_id,
        )
        for wid in (w2.work_id, w3.work_id):
            for _ in range(100):
                row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (wid,))
                if row and str(row["status"]) in {"done", "failed"}:
                    break
                await asyncio.sleep(0.05)

        r2 = rt.db.fetchone("SELECT summary FROM runs WHERE work_id = ? LIMIT 1", (w2.work_id,))
        r3 = rt.db.fetchone("SELECT summary FROM runs WHERE work_id = ? LIMIT 1", (w3.work_id,))
        assert r2 is not None
        assert str(r2["summary"]) == "alpha-persisted"
        assert r3 is not None
        assert str(r3["summary"]) == "exists=False peer_denied=True"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_oci_sandbox_agent_home_shm_and_env_file_with_spaces(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OCI sandbox mounts `/home/agent`, sets `--shm-size=256m`, and cleans `0600` env-file."""
    co_dir = tmp_path / "My Company Dir" / "co"
    work_dir = co_dir / "sandboxes" / "wrk_1" / "repo"
    agent_home = co_dir / "sandboxes" / "agents" / "agt_1" / "home"
    work_dir.mkdir(parents=True)
    agent_home.mkdir(parents=True)

    provider = OciSandboxProvider(
        company_id="co-test",
        company_dir=co_dir,
        docker_bin=sys.executable,
    )
    guest = provider.resolve_guest_paths(host_work_dir=work_dir, agent_home_dir=agent_home)
    assert guest.agent_home_dir == "/home/agent"

    captured_argv: list[str] = []
    captured_env_file: list[tuple[pathlib.Path, int, str]] = []

    class _FakeProc:
        pid = 99999
        returncode: int | None = 0
        stdin = None
        stdout = None
        stderr = None

        async def wait(self) -> int:
            return 0

    async def _fake_exec(*argv: str, **_kwargs: object) -> _FakeProc:
        captured_argv.extend(argv)
        idx = list(argv).index("--env-file")
        ef_path = pathlib.Path(argv[idx + 1])
        mode = stat.S_IMODE(ef_path.stat().st_mode)
        captured_env_file.append((ef_path, mode, ef_path.read_text(encoding="utf-8")))
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    proc = await provider.spawn_worker(
        SandboxLaunchSpec(
            run_id="run_0123456789ab",
            work_id="wrk_1",
            work_dir=work_dir,
            command=("echo", "hi"),
            env=(("SOURDOUGH_MCP_TOKEN", "mcp-tok"),),
            writable=True,
            internal_network="sourdough-internal",
            agent_home_dir=agent_home,
        )
    )
    assert "--shm-size=256m" in captured_argv
    assert any(f"source={agent_home.resolve()},target=/home/agent" in a for a in captured_argv)
    ef_path, mode, content = captured_env_file[0]
    assert ef_path.parent == (co_dir / "clones").resolve()
    assert mode == 0o600
    assert "HOME=/home/agent" in content

    await proc.cleanup()
    assert not ef_path.exists()
