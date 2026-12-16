"""Real-substrate contract tests for L1 `platform/workers.py`."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import sys
from typing import TYPE_CHECKING

import pytest

from sourdough.domain.errors import ValidationError
from sourdough.domain.types import WorkerSessionRequest, WorkerSessionResult
from sourdough.platform.containment import HostOsSandboxProvider, OciSandboxProvider
from sourdough.platform.harness_cli import UsageAccumulator, build_harness_argv
from sourdough.platform.llm_codec import compute_token_cost_micros
from sourdough.platform.secrets import SecretScrubber
from sourdough.platform.workers import (
    ScriptedWorker,
    SubprocessHarnessWorker,
)
from tests.sandbox_helpers import LocalSubprocessSandbox

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


async def test_subprocess_worker_hardening_and_scripted_worker(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone_dir = tmp_path / "clone"
    clone_dir.mkdir()
    secret_val = "sk-" + "live-secret-token-999999999999"
    scrubber = SecretScrubber((secret_val,))

    # Build argv checks: TOML/tool injection rejected; Claude & Gemini flags clean.
    bad_req = WorkerSessionRequest(
        session_id="ses_1",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="codex",
        model="gpt-5.6-luna",
        mode="standard",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "bad.jsonl"),
        prompt="- leading-dash prompt",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="a" * 64,
        allowed_mcp_tools=("bad.tool=1",),
        timeout_seconds=10,
    )
    with pytest.raises(ValidationError):
        build_harness_argv(bad_req, for_oci=False, temp_files=[], extra_env_out={})

    # Codex uses outer-sandboxed flags + ephemeral 0700 CODEX_HOME (cleaned up on exit).
    cx_tdirs: list[pathlib.Path] = []
    cx_extra: dict[str, str] = {}
    cx_req = WorkerSessionRequest(
        session_id="ses_cx",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="codex",
        model="gpt-5.6-luna",
        mode="blind_research",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "cx.jsonl"),
        prompt="hello",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="a" * 64,
        allowed_mcp_tools=("sourdough_record_finding",),
        timeout_seconds=10,
    )
    cx_argv = build_harness_argv(
        cx_req, for_oci=False, temp_files=[], extra_env_out=cx_extra, temp_dirs=cx_tdirs
    )
    assert "--dangerously-bypass-approvals-and-sandbox" in cx_argv
    assert "--skip-git-repo-check" in cx_argv
    assert "CODEX_HOME" in cx_extra
    assert len(cx_tdirs) == 1
    assert cx_tdirs[0].is_dir()
    assert (cx_tdirs[0].stat().st_mode & 0o777) == 0o700
    shutil.rmtree(cx_tdirs[0], ignore_errors=True)

    cx_oci_extra: dict[str, str] = {}
    cx_oci_argv = build_harness_argv(
        cx_req, for_oci=True, temp_files=[], extra_env_out=cx_oci_extra
    )
    assert "--dangerously-bypass-approvals-and-sandbox" in cx_oci_argv
    assert cx_oci_extra["CODEX_HOME"] == "/tmp/sd-codex-home"

    # Verify Gemini temp configs created 0o600 and cleaned up.
    tfiles: list[pathlib.Path] = []
    extra_g: dict[str, str] = {}
    g_req = WorkerSessionRequest(
        session_id="ses_g",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="gemini",
        model="gemini-2.5-pro",
        mode="standard",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "g.jsonl"),
        prompt="hello",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="b" * 64,
        allowed_mcp_tools=("sourdough_submit",),
        timeout_seconds=10,
    )
    g_argv = build_harness_argv(g_req, for_oci=False, temp_files=tfiles, extra_env_out=extra_g)
    assert "-e" in g_argv
    assert "none" in g_argv
    assert "--output-format" in g_argv
    assert "GEMINI_CLI_SYSTEM_SETTINGS_PATH" in extra_g
    assert len(tfiles) == 1
    assert (tfiles[0].stat().st_mode & 0o777) == 0o600
    g_cfg = json.loads(tfiles[0].read_text(encoding="utf-8"))
    assert g_cfg["mcp"]["allowed"] == ["sourdough"]
    assert g_cfg["mcpServers"]["sourdough"]["includeTools"] == ["sourdough_submit"]
    assert g_cfg["hooks"]["enabled"] is False
    tfiles[0].unlink()

    # Live SubprocessHarnessWorker test: stdin prompt, >64 KiB JSONL line, JSON-escaped secret.
    class _PythonMockSandbox(LocalSubprocessSandbox):
        def prepare_worker_launch(
            self,
            *,
            session_id: str,
            work_dir: pathlib.Path,
            command: Sequence[str],
            worker_env: Mapping[str, str],
            writable: bool,
            internal_network: str = "none",
            extra_ro_mounts: Sequence[tuple[pathlib.Path, str]] = (),
            extra_rw_paths: Sequence[pathlib.Path] = (),
        ) -> tuple[list[str], dict[str, str], str | None]:
            _ = (
                session_id,
                work_dir,
                command,
                writable,
                internal_network,
                extra_ro_mounts,
                extra_rw_paths,
            )
            escaped_tail = "\\u0073k-" + "live-secret-token-999999999999"
            script = (
                "import json, os, sys; prompt = sys.stdin.read();"
                "print(json.dumps({'big': 'X' * 90000}));"
                "print(json.dumps({'usage': {'input_tokens': 1000, 'output_tokens': 500}}));"
                "raw_tok = os.environ['SOURDOUGH_MCP_TOKEN'];"
                'print(\'{"item":{"type":"agent_message","text":"prompt=\' + prompt '
                f"+ ' leaked={escaped_tail} tok=' + raw_tok + '\"}}}}')"
            )
            return [sys.executable, "-c", script], dict(worker_env), None

    worker = SubprocessHarnessWorker(scrubber=scrubber, sandbox=_PythonMockSandbox())
    env_bad = WorkerSessionRequest(
        session_id="ses_env",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="codex",
        model="gpt-5.6-luna",
        mode="standard",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "env.jsonl"),
        prompt="hi",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="c" * 64,
        allowed_mcp_tools=("sourdough_submit",),
        timeout_seconds=10,
        extra_env=(("LD_PRELOAD", "/tmp/evil.so"),),
    )
    with pytest.raises(ValidationError):
        await worker.run_session(env_bad)

    ok_req = WorkerSessionRequest(
        session_id="ses_live",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="codex",
        model="gpt-5.6-luna",
        mode="standard",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "live.jsonl"),
        prompt="--resume-safely",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="d" * 64,
        llm_proxy_url="http://127.0.0.1:4311/llm-proxy",
        llm_proxy_token="e" * 64,
        allowed_mcp_tools=("sourdough_submit",),
        timeout_seconds=15,
    )
    res = await worker.run_session(ok_req)
    assert res.exit_code == 0
    assert res.cost_basis == "harness_reported"
    assert res.input_tokens == 1000
    assert res.output_tokens == 500
    assert "--resume-safely" in res.summary
    assert secret_val not in res.summary
    assert ("d" * 64) not in res.summary
    log_text = (tmp_path / "live.jsonl").read_text(encoding="utf-8")
    assert ("d" * 64) not in log_text

    # ScriptedWorker: kill_session vs outer CancelledError + summary scrubbing.
    inner_cancelled = False

    async def _slow_handler(_req: WorkerSessionRequest) -> WorkerSessionResult:
        nonlocal inner_cancelled
        try:
            await asyncio.sleep(10)
            return WorkerSessionResult(exit_code=0, summary=secret_val)
        except asyncio.CancelledError:
            inner_cancelled = True
            raise

    sw = ScriptedWorker(_slow_handler, scrubber=scrubber)
    outer = asyncio.create_task(sw.run_session(ok_req))
    await asyncio.sleep(0.05)
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    assert inner_cancelled is True

    # Regression: OCI -i stdin, empty arg in HostOsSandboxProvider, Gemini deltas, Claude 1h.
    oci = OciSandboxProvider(company_id="cmp_1", docker_bin="docker")
    oci_argv = oci.build_worker_argv(
        container_name="sd-wrk-test",
        clone_dir=clone_dir,
        internal_network="none",
        command=["codex", "exec", "-"],
        writable=True,
    )
    assert "-i" in oci_argv

    comp_dir = tmp_path / "company"
    comp_dir.mkdir()
    if sys.platform != "darwin" and shutil.which("bwrap") is None:
        monkeypatch.setattr(
            shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None
        )
    host_sb = HostOsSandboxProvider(company_dir=comp_dir, is_production=False)
    c_tfiles: list[pathlib.Path] = []
    c_req = WorkerSessionRequest(
        session_id="ses_c",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="claude",
        model="claude-sonnet-4-6",
        mode="standard",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "c.jsonl"),
        prompt="hello",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="f" * 64,
        allowed_mcp_tools=("sourdough_submit",),
        timeout_seconds=10,
    )
    c_argv = build_harness_argv(c_req, for_oci=False, temp_files=c_tfiles, extra_env_out={})
    c_oci_tfiles: list[pathlib.Path] = []
    c_oci_tdirs: list[pathlib.Path] = []
    c_oci_mounts: list[tuple[pathlib.Path, str]] = []
    c_oci_argv = build_harness_argv(
        c_req,
        for_oci=True,
        temp_files=c_oci_tfiles,
        temp_dirs=c_oci_tdirs,
        extra_env_out={},
        ro_mounts_out=c_oci_mounts,
    )
    g_oci_tfiles: list[pathlib.Path] = []
    g_oci_tdirs: list[pathlib.Path] = []
    g_oci_mounts: list[tuple[pathlib.Path, str]] = []
    g_oci_env: dict[str, str] = {}
    build_harness_argv(
        g_req,
        for_oci=True,
        temp_files=g_oci_tfiles,
        temp_dirs=g_oci_tdirs,
        extra_env_out=g_oci_env,
        ro_mounts_out=g_oci_mounts,
    )
    try:
        assert "/run/sourdough/claude-mcp.json" in c_oci_argv
        assert len(c_oci_mounts) == 1
        assert c_oci_mounts[0][1] == "/run/sourdough/claude-mcp.json"
        assert (c_oci_mounts[0][0].stat().st_mode & 0o777) == 0o444
        assert (c_oci_mounts[0][0].parent.stat().st_mode & 0o777) == 0o700
        assert g_oci_env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"] == "/run/sourdough/gemini-settings.json"
        assert len(g_oci_mounts) == 1
        assert g_oci_mounts[0][1] == "/run/sourdough/gemini-settings.json"
        assert (g_oci_mounts[0][0].stat().st_mode & 0o777) == 0o444
        assert (g_oci_mounts[0][0].parent.stat().st_mode & 0o777) == 0o700
        wrapped = host_sb.wrap_command(
            work_dir=clone_dir,
            command=c_argv,
            allow_network=True,
            writable=True,
            extra_ro_paths=tuple(c_tfiles),
        )
        assert "--setting-sources" in wrapped
        assert "" in wrapped
    finally:
        for tf in (*c_tfiles, *c_oci_tfiles, *g_oci_tfiles):
            tf.unlink(missing_ok=True)
        for td in (*c_oci_tdirs, *g_oci_tdirs):
            shutil.rmtree(td, ignore_errors=True)

    # Host-mode Claude & Gemini stage local CLI login creds ONLY when llm_proxy_url is None.
    fake_home = tmp_path / "host_home"
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".claude" / ".credentials.json").write_text('{"tok":"c"}', encoding="utf-8")
    (fake_home / ".claude" / "settings.json").write_text('{"skip":true}', encoding="utf-8")
    (fake_home / ".gemini").mkdir(parents=True)
    (fake_home / ".gemini" / "oauth_creds.json").write_text('{"tok":"g"}', encoding="utf-8")
    stage_tfiles: list[pathlib.Path] = []
    stage_tdirs: list[pathlib.Path] = []
    c_host_env: dict[str, str] = {}
    g_host_env: dict[str, str] = {}
    c_proxy_env: dict[str, str] = {}
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(pathlib.Path, "home", classmethod(lambda _cls: fake_home))
            mp.delenv("CLAUDE_CONFIG_DIR", raising=False)
            mp.delenv("GEMINI_CLI_HOME", raising=False)
            build_harness_argv(
                c_req,
                for_oci=False,
                temp_files=stage_tfiles,
                temp_dirs=stage_tdirs,
                extra_env_out=c_host_env,
            )
            build_harness_argv(
                g_req,
                for_oci=False,
                temp_files=stage_tfiles,
                temp_dirs=stage_tdirs,
                extra_env_out=g_host_env,
            )
            c_proxy_req = WorkerSessionRequest(
                session_id="ses_cp",
                task_id="tsk_1",
                agent_id="agt_1",
                harness="claude",
                model="claude-sonnet-4-6",
                mode="standard",
                clone_dir=str(clone_dir),
                log_path=str(tmp_path / "cp.jsonl"),
                prompt="hello",
                mcp_url="http://127.0.0.1:4311/mcp",
                mcp_token="f" * 64,
                llm_proxy_url="http://127.0.0.1:4311/llm-proxy",
                llm_proxy_token="a" * 64,
                allowed_mcp_tools=("sourdough_submit",),
                timeout_seconds=10,
            )
            build_harness_argv(
                c_proxy_req,
                for_oci=False,
                temp_files=stage_tfiles,
                temp_dirs=stage_tdirs,
                extra_env_out=c_proxy_env,
            )
        c_staged = pathlib.Path(c_host_env["CLAUDE_CONFIG_DIR"])
        assert (c_staged / ".credentials.json").read_text(encoding="utf-8") == '{"tok":"c"}'
        assert not (c_staged / "settings.json").exists()
        g_staged = pathlib.Path(g_host_env["GEMINI_CLI_HOME"])
        assert (g_staged / ".gemini" / "oauth_creds.json").read_text(
            encoding="utf-8"
        ) == '{"tok":"g"}'
        assert not (pathlib.Path(c_proxy_env["CLAUDE_CONFIG_DIR"]) / ".credentials.json").exists()
    finally:
        for tf in stage_tfiles:
            tf.unlink(missing_ok=True)
        for td in stage_tdirs:
            shutil.rmtree(td, ignore_errors=True)

    g_acc = UsageAccumulator("gemini")
    g_acc.ingest_line(
        json.dumps(
            {"type": "message", "role": "assistant", "content": "The answer is ", "delta": True}
        )
    )
    g_acc.ingest_line(
        json.dumps({"type": "message", "role": "assistant", "content": "42.", "delta": True})
    )
    assert g_acc.last_summary == "The answer is 42."
    # Multi-turn Gemini: tool event resets delta buffer so final answer isn't crowded out.
    g_acc.ingest_line(
        json.dumps({"type": "message", "role": "assistant", "content": "P" * 4500, "delta": True})
    )
    g_acc.ingest_line(json.dumps({"type": "tool_use", "tool_name": "sourdough_company_state"}))
    g_acc.ingest_line(
        json.dumps({"type": "message", "role": "assistant", "content": "Final ", "delta": True})
    )
    g_acc.ingest_line(
        json.dumps({"type": "message", "role": "assistant", "content": "result.", "delta": True})
    )
    assert g_acc.last_summary == "Final result."

    c_acc = UsageAccumulator("claude", model="claude-sonnet-4-6")
    c_acc.ingest_line(
        json.dumps(
            {
                "type": "result",
                "usage": {
                    "input_tokens": 0,
                    "cache_creation_input_tokens": 10_000,
                    "cache_creation": {"ephemeral_1h_input_tokens": 10_000},
                    "output_tokens": 0,
                },
            }
        )
    )
    assert c_acc.cache_creation_1h_tokens == 10_000
    assert c_acc.cost_micros == 60_000
    assert (
        compute_token_cost_micros(
            model="claude-sonnet-4-6",
            input_tokens=c_acc.input_tokens,
            cached_input_tokens=c_acc.cached_tokens,
            cache_creation_input_tokens=c_acc.cache_creation_tokens,
            cache_creation_1h_input_tokens=c_acc.cache_creation_1h_tokens,
            output_tokens=c_acc.output_tokens,
        )
        == 60_000
    )


async def test_surviving_child_killed_and_per_request_long_context_pricing(
    tmp_path: pathlib.Path,
) -> None:
    # 1. Per-request long-context pricing: 2 x 150k input on claude-sonnet-4-5 = 930k micros,
    # NOT 1,845k micros; duplicate msg_id blocks are deduplicated; total_cost_usd respected.
    c_multi = UsageAccumulator("claude", model="claude-sonnet-4-5")
    c_multi.ingest_line(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "msg_1",
                    "usage": {"input_tokens": 150_000, "output_tokens": 200},
                },
            }
        )
    )
    c_multi.ingest_line(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "msg_1",
                    "usage": {"input_tokens": 150_000, "output_tokens": 1_000},
                },
            }
        )
    )
    c_multi.ingest_line(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "msg_2",
                    "usage": {"input_tokens": 150_000, "output_tokens": 1_000},
                },
            }
        )
    )
    c_multi.ingest_line(
        json.dumps(
            {
                "type": "result",
                "usage": {"input_tokens": 300_000, "output_tokens": 2_000},
            }
        )
    )
    assert c_multi.input_tokens == 300_000
    assert c_multi.output_tokens == 2_000
    assert c_multi.cost_micros == 930_000

    c_usd = UsageAccumulator("claude", model="claude-sonnet-4-5")
    c_usd.ingest_line(
        json.dumps(
            {
                "type": "result",
                "total_cost_usd": 0.93,
                "usage": {"input_tokens": 300_000, "output_tokens": 2_000},
            }
        )
    )
    assert c_usd.reported_cost_micros == 930_000

    # Codex multi-turn long-context threshold (gpt-5.4 threshold=272k): 2 x 200k priced standard.
    single_cost = compute_token_cost_micros(
        model="gpt-5.4", input_tokens=200_000, cached_input_tokens=0, output_tokens=1_000
    )
    codex_acc = UsageAccumulator("codex", model="gpt-5.4")
    for _ in range(2):
        codex_acc.ingest_line(
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 200_000, "output_tokens": 1_000},
                }
            )
        )
    assert codex_acc.input_tokens == 400_000
    assert codex_acc.cost_micros == 2 * single_cost

    # Gemini total_tokens remainder recovers thinking tokens without double-counting.
    gem_acc = UsageAccumulator("gemini", model="gemini-2.5-pro")
    gem_acc.ingest_line(
        json.dumps(
            {
                "type": "result",
                "stats": {"input_tokens": 900, "output_tokens": 40, "total_tokens": 1_540},
            }
        )
    )
    assert gem_acc.output_tokens == 640
    assert gem_acc.cost_micros == compute_token_cost_micros(
        model="gemini-2.5-pro", input_tokens=900, cached_input_tokens=0, output_tokens=640
    )

    # 2. Exited parent + surviving child holding stdout: both timeout and kill_session reap PGID.
    clone_dir = tmp_path / "clone_pg"
    clone_dir.mkdir()
    pid_file = tmp_path / "child.pid"

    class _OrphanChildSandbox(LocalSubprocessSandbox):
        def prepare_worker_launch(
            self,
            *,
            session_id: str,
            work_dir: pathlib.Path,
            command: Sequence[str],
            worker_env: Mapping[str, str],
            writable: bool,
            internal_network: str = "none",
            extra_ro_mounts: Sequence[tuple[pathlib.Path, str]] = (),
            extra_rw_paths: Sequence[pathlib.Path] = (),
        ) -> tuple[list[str], dict[str, str], str | None]:
            _ = (
                session_id,
                work_dir,
                command,
                writable,
                internal_network,
                extra_ro_mounts,
                extra_rw_paths,
            )
            code = (
                "import os, pathlib, subprocess, sys; "
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8'); "
                "os._exit(0)"
            )
            return [sys.executable, "-c", code], dict(worker_env), None

    worker = SubprocessHarnessWorker(scrubber=SecretScrubber(), sandbox=_OrphanChildSandbox())
    base_req = WorkerSessionRequest(
        session_id="ses_pg_timeout",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="codex",
        model="gpt-5.6-luna",
        mode="standard",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "pg_to.jsonl"),
        prompt="hi",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="a" * 64,
        allowed_mcp_tools=("sourdough_submit",),
        timeout_seconds=1,
    )
    res_to = await worker.run_session(base_req)
    assert res_to.timed_out is True
    assert res_to.killed is True
    child_pid_to = int(pid_file.read_text(encoding="utf-8"))
    await asyncio.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid_to, 0)

    pid_file.unlink()
    kill_req = WorkerSessionRequest(
        session_id="ses_pg_kill",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="codex",
        model="gpt-5.6-luna",
        mode="standard",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "pg_kill.jsonl"),
        prompt="hi",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="a" * 64,
        allowed_mcp_tools=("sourdough_submit",),
        timeout_seconds=15,
    )
    run_task = asyncio.create_task(worker.run_session(kill_req))
    for _ in range(40):
        if pid_file.exists():
            break
        await asyncio.sleep(0.05)
    assert pid_file.exists()
    child_pid_kill = int(pid_file.read_text(encoding="utf-8"))
    await asyncio.sleep(0.1)  # Give leader time to exit while child keeps stdout open.
    await worker.kill_session("ses_pg_kill")
    res_kill = await asyncio.wait_for(run_task, timeout=5.0)
    assert res_kill.killed is True
    assert res_kill.exit_code == -9
    await asyncio.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid_kill, 0)

    # 3. Normal completion with detached background child (redirected stdio) also reaps PGID.
    pid_file.unlink()

    class _DetachedChildSandbox(LocalSubprocessSandbox):
        def prepare_worker_launch(
            self,
            *,
            session_id: str,
            work_dir: pathlib.Path,
            command: Sequence[str],
            worker_env: Mapping[str, str],
            writable: bool,
            internal_network: str = "none",
            extra_ro_mounts: Sequence[tuple[pathlib.Path, str]] = (),
            extra_rw_paths: Sequence[pathlib.Path] = (),
        ) -> tuple[list[str], dict[str, str], str | None]:
            _ = (
                session_id,
                work_dir,
                command,
                writable,
                internal_network,
                extra_ro_mounts,
                extra_rw_paths,
            )
            code = (
                "import pathlib, subprocess, sys; "
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')"
            )
            return [sys.executable, "-c", code], dict(worker_env), None

    worker_det = SubprocessHarnessWorker(scrubber=SecretScrubber(), sandbox=_DetachedChildSandbox())
    det_req = WorkerSessionRequest(
        session_id="ses_pg_normal",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="codex",
        model="gpt-5.6-luna",
        mode="standard",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "pg_det.jsonl"),
        prompt="hi",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="a" * 64,
        allowed_mcp_tools=("sourdough_submit",),
        timeout_seconds=15,
    )
    res_det = await worker_det.run_session(det_req)
    assert res_det.exit_code == 0
    assert res_det.killed is False
    child_pid_det = int(pid_file.read_text(encoding="utf-8"))
    await asyncio.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid_det, 0)


def test_codex_home_never_exposes_host_auth_when_llm_proxy_configured(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sourdough.platform.harness_cli import _prepare_codex_home

    fake_home = tmp_path / "codex_home"
    fake_home.mkdir()
    (fake_home / "auth.json").write_text('{"token": "personal"}', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(fake_home))

    proxy_dirs: list[pathlib.Path] = []
    local_dirs: list[pathlib.Path] = []
    try:
        proxy_dir = pathlib.Path(_prepare_codex_home(proxy_dirs, allow_host_auth=False))
        assert not (proxy_dir / "auth.json").exists()

        local_dir = pathlib.Path(_prepare_codex_home(local_dirs, allow_host_auth=True))
        copied = local_dir / "auth.json"
        assert copied.is_file()
        assert not copied.is_symlink()
        assert (copied.stat().st_mode & 0o777) == 0o600
    finally:
        for d in (*proxy_dirs, *local_dirs):
            shutil.rmtree(d, ignore_errors=True)


async def test_worker_oci_staging_path_proxy_url_validation_and_multiline_pem_scrub(
    tmp_path: pathlib.Path,
) -> None:
    comp_dir = tmp_path / "company"
    clone_dir = comp_dir / "clones" / "ses_oci"
    clone_dir.mkdir(parents=True)
    c_req = WorkerSessionRequest(
        session_id="ses_oci",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="claude",
        model="claude-sonnet-4-6",
        mode="standard",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "oci.jsonl"),
        prompt="hello",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="a" * 64,
        allowed_mcp_tools=("sourdough_submit",),
        timeout_seconds=10,
    )
    with pytest.raises(ValidationError):
        build_harness_argv(c_req, for_oci=True, temp_files=[], extra_env_out={})
    tfiles: list[pathlib.Path] = []
    tdirs: list[pathlib.Path] = []
    mounts: list[tuple[pathlib.Path, str]] = []
    build_harness_argv(
        c_req,
        for_oci=True,
        temp_files=tfiles,
        temp_dirs=tdirs,
        extra_env_out={},
        ro_mounts_out=mounts,
    )
    try:
        # Staged under <company_dir>/runtime (Colima/Docker VM-shared), never /tmp.
        assert mounts[0][0].is_relative_to((comp_dir / "runtime").resolve())
    finally:
        for d in tdirs:
            shutil.rmtree(d, ignore_errors=True)

    bad_proxy = WorkerSessionRequest(
        session_id="ses_bad_px",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="codex",
        model="gpt-5.6-luna",
        mode="standard",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "bad.jsonl"),
        prompt="hi",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="a" * 64,
        llm_proxy_url="http://127.0.0.1:4311/llm\r\nX: 1",
        llm_proxy_token="b" * 64,
        allowed_mcp_tools=("sourdough_submit",),
        timeout_seconds=10,
    )
    with pytest.raises(ValidationError):
        build_harness_argv(bad_proxy, for_oci=False, temp_files=[], extra_env_out={})

    # Multi-line PEM private key body emitted on stdout is redacted across lines in log file.
    from sourdough.platform.workers import _session_scrubbers, _stream_process_output

    pem_hdr = "".join(("-----BEGIN ", "PRIVATE KEY-----"))
    pem_ftr = "".join(("-----END ", "PRIVATE KEY-----"))
    stream = asyncio.StreamReader()
    stream.feed_data(f"{pem_hdr}\nSUPERSECRETBASE64BODY12345\n{pem_ftr}\nok-after\n".encode())
    stream.feed_eof()
    out_buf: list[str] = []

    class _BufWriter:
        def write(self, s: str) -> int:
            out_buf.append(s)
            return len(s)

        def flush(self) -> None:
            pass

    acc = UsageAccumulator("codex", model="gpt-5.6-luna", rate_cards={})
    _, stream_scrub = _session_scrubbers(SecretScrubber(), c_req)
    await _stream_process_output(
        stream,
        log_fh=_BufWriter(),
        scrub=stream_scrub,
        acc=acc,
    )
    joined = "".join(out_buf)
    assert "SUPERSECRETBASE64BODY12345" not in joined
    assert "ok-after" in joined

    # Regression: an unterminated PEM marker redacts persisted logs without dropping usage JSON.
    unterm_stream = asyncio.StreamReader()
    usage_line = json.dumps(
        {"type": "turn.completed", "usage": {"input_tokens": 120, "output_tokens": 30}}
    )
    unterm_stream.feed_data(f"explaining {pem_hdr}\n{usage_line}\n".encode())
    unterm_stream.feed_eof()
    unterm_buf: list[str] = []

    class _UntermWriter:
        def write(self, s: str) -> int:
            unterm_buf.append(s)
            return len(s)

        def flush(self) -> None:
            pass

    acc2 = UsageAccumulator("codex", model="gpt-5.6-luna", rate_cards={})
    _, stream_scrub2 = _session_scrubbers(SecretScrubber(), c_req)
    await _stream_process_output(
        unterm_stream, log_fh=_UntermWriter(), scrub=stream_scrub2, acc=acc2
    )
    assert acc2.saw_usage is True
    assert acc2.input_tokens == 120
    assert acc2.output_tokens == 30
    assert "turn.completed" not in "".join(unterm_buf)

    # Regression: a registered secret crossing or exceeding the 4,000-char summary cutoff is
    # scrubbed BEFORE truncation so no partial secret prefix survives in sessions.summary.
    boundary_secret = "BOUNDARY_SECRET_" + ("Z" * 80)
    huge_secret = "HUGE_SECRET_" + ("Q" * 4500)
    sec_scrubber = SecretScrubber((boundary_secret, huge_secret))
    stateless_scrub, _ = _session_scrubbers(sec_scrubber, c_req)
    acc3 = UsageAccumulator(
        "codex", model="gpt-5.6-luna", rate_cards={}, summary_scrub=stateless_scrub
    )
    acc3.ingest_line(
        json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": ("A" * 3980) + boundary_secret},
            }
        )
    )
    assert "BOUNDARY_SECRET_" not in acc3.last_summary
    acc3.ingest_line(
        json.dumps(
            {"type": "item.completed", "item": {"type": "agent_message", "text": huge_secret}}
        )
    )
    assert "HUGE_SECRET_" not in acc3.last_summary
    assert "[REDACTED:secret]" in acc3.last_summary


@pytest.mark.asyncio
async def test_subprocess_worker_codex_overrides_and_claude_gemini_ext_mcp(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sourdough.platform.harness_cli import validate_codex_config_overrides

    overrides = validate_codex_config_overrides(
        (
            ("features.shell_tool", "false"),
            ("features.unified_exec", "false"),
            ("features.code_mode", "false"),
            ("model_reasoning_effort", '"low"'),
            ("model_provider", '"custom_openai"'),
            ("model_providers.custom_openai.base_url", '"https://api.test"'),
        )
    )
    for bad_key, bad_val in (
        ("mcp_servers.evil.url", '"http://x"'),
        ("hooks.pre_run", '"echo hi"'),
        ("sandbox_mode", '"danger-full-access"'),
        ("model_reasoning_effort", '"bad\\nval"'),
        ("model_reasoning_effort", '{"nested": 1}'),
    ):
        with pytest.raises(ValidationError):
            validate_codex_config_overrides(((bad_key, bad_val),))

    company_dir = tmp_path / "company"
    company_dir.mkdir()
    clone_dir = tmp_path / "clone"
    clone_dir.mkdir()
    fake_codex = tmp_path / "host_codex"
    fake_codex.mkdir()
    (fake_codex / "auth.json").write_text('{"tokens": {"access_token": "oauth"}}', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(fake_codex))

    sandbox = HostOsSandboxProvider(company_dir=company_dir, is_production=False)
    captured: dict[str, object] = {}

    def _fake_prepare(
        *,
        session_id: str,
        work_dir: pathlib.Path,
        command: list[str],
        worker_env: dict[str, str],
        writable: bool,
        internal_network: str = "none",
        extra_ro_mounts: tuple[tuple[pathlib.Path, str], ...] = (),
        extra_rw_paths: tuple[pathlib.Path, ...] = (),
    ) -> tuple[list[str], dict[str, str], None]:
        _ = (session_id, work_dir, internal_network, extra_ro_mounts, extra_rw_paths)
        captured["writable"] = writable
        captured["command"] = list(command)
        captured["env"] = dict(worker_env)
        captured["has_auth_json"] = (pathlib.Path(worker_env["CODEX_HOME"]) / "auth.json").exists()
        script = (
            "import json, sys; _ = sys.stdin.read(); "
            "print(json.dumps({'type': 'turn.completed', 'usage': "
            "{'input_tokens': 50, 'cached_input_tokens': 10, 'output_tokens': 5}}))"
        )
        return [sys.executable, "-c", script], dict(worker_env), None

    monkeypatch.setattr(sandbox, "prepare_worker_launch", _fake_prepare)
    worker = SubprocessHarnessWorker(
        scrubber=SecretScrubber(),
        sandbox=sandbox,
        codex_config_overrides=overrides,
    )
    req = WorkerSessionRequest(
        session_id="ses_host_cfg",
        task_id="tsk_1",
        agent_id="agt_1",
        harness="codex",
        model="gpt-5.6-luna",
        mode="review",
        clone_dir=str(clone_dir),
        log_path=str(tmp_path / "host_cfg.jsonl"),
        prompt="audit",
        mcp_url="http://127.0.0.1:4311/mcp",
        mcp_token="a" * 64,
        allowed_mcp_tools=("sourdough_record_finding",),
        timeout_seconds=15,
    )
    res = await worker.run_session(req)
    assert res.exit_code == 0
    assert res.input_tokens == 50
    assert captured["writable"] is False
    assert captured["has_auth_json"] is True
    cmd_list = captured["command"]
    assert isinstance(cmd_list, list)
    joined = " ".join(str(x) for x in cmd_list)
    assert "features.shell_tool=false" in joined
    assert 'model_reasoning_effort="low"' in joined

    tfiles: list[pathlib.Path] = []
    tdirs: list[pathlib.Path] = []
    try:
        claude_std = build_harness_argv(
            WorkerSessionRequest(
                session_id="ses_cl_std",
                task_id="tsk_1",
                agent_id="agt_1",
                harness="claude",
                model="claude-sonnet-4-6",
                mode="standard",
                clone_dir=str(clone_dir),
                log_path=str(tmp_path / "cl.jsonl"),
                prompt="hi",
                mcp_url="http://127.0.0.1:4311/mcp",
                mcp_token="b" * 64,
                allowed_mcp_tools=("sourdough_submit", "sourdough_external_call"),
                timeout_seconds=15,
            ),
            for_oci=False,
            temp_files=tfiles,
            extra_env_out={},
            temp_dirs=tdirs,
        )
        assert "mcp__sourdough__ext__*" in claude_std[claude_std.index("--allowedTools") + 1]
        claude_rev = build_harness_argv(
            WorkerSessionRequest(
                session_id="ses_cl_rev",
                task_id="tsk_1",
                agent_id="agt_1",
                harness="claude",
                model="claude-sonnet-4-6",
                mode="review",
                clone_dir=str(clone_dir),
                log_path=str(tmp_path / "cl2.jsonl"),
                prompt="hi",
                mcp_url="http://127.0.0.1:4311/mcp",
                mcp_token="c" * 64,
                allowed_mcp_tools=("sourdough_record_finding", "sourdough_company_state"),
                timeout_seconds=15,
            ),
            for_oci=False,
            temp_files=tfiles,
            extra_env_out={},
            temp_dirs=tdirs,
        )
        assert "mcp__sourdough__ext__*" not in claude_rev[claude_rev.index("--allowedTools") + 1]

        # Gemini standard mode defers tool filtering to server (enabling ext__*); review locks list.
        gem_std_env: dict[str, str] = {}
        build_harness_argv(
            WorkerSessionRequest(
                session_id="ses_gm_std",
                task_id="tsk_1",
                agent_id="agt_1",
                harness="gemini",
                model="gemini-2.5-pro",
                mode="standard",
                clone_dir=str(clone_dir),
                log_path=str(tmp_path / "gm1.jsonl"),
                prompt="hi",
                mcp_url="http://127.0.0.1:4311/mcp",
                mcp_token="d" * 64,
                allowed_mcp_tools=("sourdough_submit", "sourdough_external_call"),
                timeout_seconds=15,
            ),
            for_oci=False,
            temp_files=tfiles,
            extra_env_out=gem_std_env,
            temp_dirs=tdirs,
        )
        gem_std_cfg = json.loads(
            pathlib.Path(gem_std_env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"]).read_text(encoding="utf-8")
        )
        assert "includeTools" not in gem_std_cfg["mcpServers"]["sourdough"]

        gem_rev_env: dict[str, str] = {}
        build_harness_argv(
            WorkerSessionRequest(
                session_id="ses_gm_rev",
                task_id="tsk_1",
                agent_id="agt_1",
                harness="gemini",
                model="gemini-2.5-pro",
                mode="review",
                clone_dir=str(clone_dir),
                log_path=str(tmp_path / "gm2.jsonl"),
                prompt="hi",
                mcp_url="http://127.0.0.1:4311/mcp",
                mcp_token="e" * 64,
                allowed_mcp_tools=("sourdough_record_finding", "sourdough_company_state"),
                timeout_seconds=15,
            ),
            for_oci=False,
            temp_files=tfiles,
            extra_env_out=gem_rev_env,
            temp_dirs=tdirs,
        )
        gem_rev_cfg = json.loads(
            pathlib.Path(gem_rev_env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"]).read_text(encoding="utf-8")
        )
        assert gem_rev_cfg["mcpServers"]["sourdough"]["includeTools"] == [
            "sourdough_record_finding",
            "sourdough_company_state",
        ]

        # ContainerSandboxProvider executes end-to-end through SubprocessHarnessWorker cleanly
        # with required distinct worker UID/GID and cleared supplementary groups.
        from sourdough.platform.containment import ContainerSandboxProvider

        spawn_kwargs: list[dict[str, object]] = []

        async def _fake_spawn(*_a: object, **kw: object) -> object:
            spawn_kwargs.append(dict(kw))
            return object()

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(os, "geteuid", lambda: 0)
            mp.setattr(
                "sourdough.platform.containment._resolve_worker_identity",
                lambda _u: (1001, 1001, "worker", "/home/worker"),
            )
            mp.setattr(os, "fchown", lambda _fd, _u, _g: None)
            mp.setattr(os, "chown", lambda *_a, **_kw: None)
            csb = ContainerSandboxProvider(
                company_dir=company_dir, is_production=False, worker_user="worker"
            )
            mp.setattr(os, "geteuid", os.getuid)
            c_worker = SubprocessHarnessWorker(scrubber=SecretScrubber(), sandbox=csb)
            assert csb.is_oci is False
            assert csb.subprocess_user_group == (1001, 1001)
            c_argv, c_env, c_sid = csb.prepare_worker_launch(
                session_id="ses_csb",
                work_dir=clone_dir,
                command=[sys.executable, "-c", "print('ok')"],
                worker_env={"SOURDOUGH_MCP_TOKEN": "tok"},
                writable=True,
            )
            assert c_sid is None
            assert c_argv[0] == sys.executable
            assert c_env["SOURDOUGH_MCP_TOKEN"] == "tok"
            mp.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
            await c_worker._spawn_worker_process(c_argv, cwd=str(clone_dir), env=c_env)
        assert spawn_kwargs[-1]["user"] == 1001
        assert spawn_kwargs[-1]["group"] == 1001
        assert spawn_kwargs[-1]["extra_groups"] == []
        # Host API keys are never auto-forwarded into worker env without LlmBudgetProxy.
        from sourdough.platform.harness_cli import build_worker_env

        monkeypatch.setenv("OPENAI_API_KEY", "sk-never-forward-raw-host-key")
        c_worker_env = build_worker_env(req, for_oci=False)
        assert "OPENAI_API_KEY" not in c_worker_env
        assert "CODEX_API_KEY" not in c_worker_env
        assert c_worker_env["SOURDOUGH_MCP_TOKEN"] == "a" * 64
    finally:
        for f in tfiles:
            f.unlink(missing_ok=True)
        for d in tdirs:
            shutil.rmtree(d, ignore_errors=True)
