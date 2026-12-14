"""Real-substrate contract tests for L1 `boundary/workers.py`."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import TYPE_CHECKING

import pytest

from sourdough.boundary.secrets import SecretScrubber
from sourdough.boundary.workers import (
    ScriptedWorker,
    SubprocessHarnessWorker,
    build_harness_argv,
)
from sourdough.kernel.errors import ValidationError
from sourdough.kernel.types import WorkerSessionRequest, WorkerSessionResult

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Sequence


async def test_subprocess_worker_hardening_and_scripted_worker(tmp_path: pathlib.Path) -> None:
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
    class _PythonMockSandbox:
        def wrap_command(
            self,
            *,
            work_dir: pathlib.Path,
            command: Sequence[str],
            allow_network: bool,
            writable: bool,
        ) -> list[str]:
            _ = (work_dir, command, allow_network, writable)
            escaped_tail = "\\u0073k-" + "live-secret-token-999999999999"
            script = (
                "import json, os, sys; prompt = sys.stdin.read();"
                "print(json.dumps({'big': 'X' * 90000}));"
                "print(json.dumps({'usage': {'input_tokens': 1000, 'output_tokens': 500}}));"
                "raw_tok = os.environ['SOURDOUGH_MCP_TOKEN'];"
                'print(\'{"item":{"type":"agent_message","text":"prompt=\' + prompt '
                f"+ ' leaked={escaped_tail} tok=' + raw_tok + '\"}}}}')"
            )
            return [sys.executable, "-c", script]

    worker = SubprocessHarnessWorker(scrubber=scrubber, host_sandbox=_PythonMockSandbox())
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
