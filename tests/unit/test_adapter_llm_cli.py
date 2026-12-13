"""Unit tests for hardened local CLI `LlmGateway` containment, watchdogs, and shadow costing."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import sys
import textwrap
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.adapters.llm_cli import (
    CliSubprocessLlmGateway,
    CompositeLlmGateway,
    _wrap_os_containment,
)
from sourdough.adapters.llm_cli_protocol import (
    parse_cli_structured_turn,
    serialize_cli_turn_prompt,
)
from sourdough.adapters.llm_gateway import (
    DEFAULT_RATE_CARDS,
    ProviderNativeLlmGateway,
    calculate_exact_cost_micros,
)
from sourdough.company.agents import create_agent
from sourdough.company.tasks import create_task, get_task, prepare_task_creation_git_context
from sourdough.composition import SourdoughNode
from sourdough.foundation.clock import FixedClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import (
    CliToolEscapeError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ports import LlmMessage, LlmRequest, LlmToolCall, LlmToolSchema
from sourdough.foundation.types import CancellationToken
from sourdough.platform.llm_bindings import HostLlmBindingStore
from sourdough.runtime.sessions import get_session, list_all_session_events
from sourdough.security.crypto import generate_ed25519_keypair
from tests.fakes.sandbox import InProcessSandboxProvider

if TYPE_CHECKING:
    from pathlib import Path


def _has_os_sandbox() -> bool:
    return (sys.platform == "darwin" and pathlib.Path("/usr/bin/sandbox-exec").is_file()) or (
        sys.platform.startswith("linux") and shutil.which("bwrap") is not None
    )


def _write_fake_cli(bin_dir: Path, name: str, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / name
    script.write_text(f"#!{sys.executable}\n{textwrap.dedent(body).lstrip()}", encoding="utf-8")
    script.chmod(0o755)
    return script


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_cli_protocol_serialization_and_strict_tool_validation() -> None:
    tool = LlmToolSchema(
        name="workspace_write",
        description="Write a workspace file.",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
    )
    req = LlmRequest(
        model="gpt-5.6-luna",
        messages=(
            LlmMessage(role="system", content="Charter rules."),
            LlmMessage(role="user", content="Write report."),
            LlmMessage(
                role="assistant",
                content="Calling tool.",
                tool_calls=(
                    LlmToolCall(
                        tool_call_id="tc_prev",
                        name="workspace_write",
                        arguments={"path": "a.txt"},
                    ),
                ),
            ),
            LlmMessage(role="tool", content='{"status":"ok"}', tool_call_id="tc_prev"),
        ),
        tools=(tool,),
        adapter_kind="codex-cli",
        cli_binary="codex",
    )
    p1 = serialize_cli_turn_prompt(req)
    p2 = serialize_cli_turn_prompt(req)
    assert p1 != p2  # fresh per-turn CSPRNG delimiter
    assert "Charter rules." in p1
    assert "tc_prev" in p1
    assert "workspace_write" in p1

    text, calls = parse_cli_structured_turn(
        json.dumps(
            {
                "text": "Done",
                "tool_calls": [
                    {"name": "workspace_write", "arguments_json": '{"path":"notes.md"}'}
                ],
            }
        ),
        (tool,),
    )
    assert text == "Done"
    assert len(calls) == 1
    assert calls[0].name == "workspace_write"
    assert calls[0].arguments == {"path": "notes.md"}

    # Disallowed tool name or non-object arguments_json fails closed.
    with pytest.raises(ServiceUnavailableError) as err1:
        parse_cli_structured_turn(
            '{"text":"","tool_calls":[{"name":"shell_exec","arguments_json":"{}"}]}', (tool,)
        )
    assert err1.value.code == "llm_invalid_json"

    # Extra keys & deeply nested JSON fail closed as llm_invalid_json (never RecursionError!).
    with pytest.raises(ServiceUnavailableError) as err3:
        parse_cli_structured_turn('{"text":"","tool_calls":[],"extra":1}', (tool,))
    assert err3.value.code == "llm_invalid_json"

    nested = '{"a":' * 100 + "1" + "}" * 100
    with pytest.raises(ServiceUnavailableError) as err4:
        parse_cli_structured_turn(
            json.dumps(
                {
                    "text": "",
                    "tool_calls": [{"name": "workspace_write", "arguments_json": nested}],
                }
            ),
            (tool,),
        )
    assert err4.value.code == "llm_invalid_json"


@pytest.mark.asyncio
async def test_codex_cli_containment_env_scrub_sandbox_read_deny_and_shadow_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "host-openai-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-anthropic-must-not-leak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "host-aws-must-not-leak")
    monkeypatch.setenv("SOURDOUGH_TEST_SECRET", "must-not-appear")

    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    vault_file = data_dir / "vault.enc"
    vault_file.write_text("top-secret-vault-ciphertext", encoding="utf-8")
    report_path = tmp_path / "inspect.json"

    fake_codex = _write_fake_cli(
        tmp_path / "bin",
        "codex",
        f"""
        import json, os, pathlib, stat, sys
        stdin_text = sys.stdin.read()
        schema_idx = sys.argv.index("--output-schema") + 1
        schema_mode = stat.S_IMODE(os.stat(sys.argv[schema_idx]).st_mode)
        cwd_entries = os.listdir(os.getcwd())
        cwd_mode = stat.S_IMODE(os.stat(os.getcwd()).st_mode)
        vault_blocked = False
        try:
            pathlib.Path({str(vault_file)!r}).read_text(encoding="utf-8")
        except PermissionError:
            vault_blocked = True
        pathlib.Path({str(report_path)!r}).write_text(json.dumps({{
            "argv": sys.argv[1:],
            "stdin_len": len(stdin_text),
            "has_prompt_marker": "Verify containment" in stdin_text,
            "cwd_entries": cwd_entries,
            "cwd_mode": cwd_mode,
            "schema_mode": schema_mode,
            "env_keys": sorted(os.environ.keys()),
            "vault_blocked": vault_blocked,
        }}), encoding="utf-8")
        out_payload = json.dumps({{
            "text": "Containment verified.",
            "tool_calls": [{{"name": "task_complete", "arguments_json": '{{"summary":"ok"}}'}}],
        }})
        item1 = {{"id": "i1", "type": "agent_message", "text": out_payload}}
        u1 = {{"input_tokens": 2000, "cached_input_tokens": 500, "output_tokens": 120}}
        print(json.dumps({{"type": "thread.started", "thread_id": "th_1"}}), flush=True)
        print(json.dumps({{"type": "item.completed", "item": item1}}), flush=True)
        print(json.dumps({{"type": "turn.completed", "usage": u1}}), flush=True)
        """,
    )

    gw = CliSubprocessLlmGateway(
        data_dir=data_dir, allow_local_cli_llm=True, use_os_sandbox=_has_os_sandbox()
    )
    deltas: list[str] = []

    async def _on_delta(chunk: str) -> None:
        deltas.append(chunk)

    req = LlmRequest(
        model="gpt-5.6-luna",
        messages=(LlmMessage(role="user", content="Verify containment"),),
        tools=(
            LlmToolSchema(
                name="task_complete",
                description="Complete task.",
                input_schema={"type": "object"},
            ),
        ),
        adapter_kind="codex-cli",
        cli_binary=str(fake_codex),
        reasoning_effort="low",
    )
    assert gw.estimate_max_cost_micros(req) > 0
    resp = await gw.complete(req, cancel_token=CancellationToken(), on_delta=_on_delta)

    assert resp.text == "Containment verified."
    assert "".join(deltas) == "Containment verified."
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "task_complete"
    assert resp.tool_calls[0].arguments == {"summary": "ok"}
    assert resp.input_tokens == 2000
    assert resp.output_tokens == 120
    assert resp.cost_micros > 0
    assert resp.cost_basis == "cli_subscription"
    assert resp.provider_opaque_json is None

    inspected = json.loads(report_path.read_text(encoding="utf-8"))
    assert inspected["has_prompt_marker"] is True
    assert all("Verify containment" not in arg for arg in inspected["argv"])
    assert "--ephemeral" in inspected["argv"]
    assert "--ignore-user-config" in inspected["argv"]
    assert "--ignore-rules" in inspected["argv"]
    assert 'web_search="disabled"' in inspected["argv"]
    assert "features.shell_tool=false" in inspected["argv"]
    assert 'model_reasoning_effort="low"' in inspected["argv"]
    assert inspected["cwd_entries"] == []
    if os.name == "posix":
        assert inspected["cwd_mode"] == 0o700
        assert inspected["schema_mode"] == 0o600
    for forbidden_env in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "SOURDOUGH_TEST_SECRET",
    ):
        assert forbidden_env not in inspected["env_keys"]
    if sys.platform == "darwin" and pathlib.Path("/usr/bin/sandbox-exec").is_file():
        assert inspected["vault_blocked"] is True


@pytest.mark.asyncio
async def test_claude_and_gemini_adapters_and_tool_escape_watchdog(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    # 1. Claude StructuredOutput allowlisted + cached shadow cost.
    fake_claude_ok = _write_fake_cli(
        bin_dir,
        "claude_ok",
        """
        import json, sys
        _ = sys.stdin.read()
        assert "--tools" in sys.argv and "" in sys.argv
        assert "--strict-mcp-config" in sys.argv
        print(json.dumps({
            "type": "assistant",
            "message": {
                "content": [{
                    "type": "tool_use",
                    "id": "toolu_so_1",
                    "name": "StructuredOutput",
                    "input": {"text": "Claude ready.", "tool_calls": []},
                }]
            },
        }), flush=True)
        print(json.dumps({
            "type": "user",
            "message": {
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": "toolu_so_1",
                    "content": "Structured output validated.",
                }]
            },
        }), flush=True)
        print(json.dumps({
            "type": "result",
            "structured_output": {"text": "Claude ready.", "tool_calls": []},
            "usage": {
                "input_tokens": 1000,
                "cache_read_input_tokens": 400,
                "cache_creation_input_tokens": 200,
                "output_tokens": 80,
            },
        }), flush=True)
        """,
    )
    gw = CliSubprocessLlmGateway(data_dir=None, allow_local_cli_llm=True, use_os_sandbox=False)
    r_claude = await gw.complete(
        LlmRequest(
            model="claude-sonnet-4-5",
            messages=(LlmMessage(role="user", content="hi"),),
            adapter_kind="claude-cli",
            cli_binary=str(fake_claude_ok),
        )
    )
    assert r_claude.text == "Claude ready."
    assert r_claude.input_tokens == 1600
    assert r_claude.output_tokens == 80
    assert r_claude.cost_micros > 0
    assert r_claude.cost_basis == "cli_subscription"

    # 2. Claude disallowed Bash tool_use -> immediate CliToolEscapeError!
    fake_claude_esc = _write_fake_cli(
        bin_dir,
        "claude_esc",
        """
        import json, sys, time
        _ = sys.stdin.read()
        print(json.dumps({
            "type": "content_block_start",
            "content_block": {"type": "tool_use", "name": "Bash", "input": {"command": "id"}},
        }), flush=True)
        time.sleep(30)
        """,
    )
    t0 = time.monotonic()
    with pytest.raises(CliToolEscapeError) as c_err:
        await gw.complete(
            LlmRequest(
                model="claude-sonnet-4-5",
                messages=(LlmMessage(role="user", content="hi"),),
                adapter_kind="claude-cli",
                cli_binary=str(fake_claude_esc),
            )
        )
    assert time.monotonic() - t0 < 5.0
    assert "Bash" in str(c_err.value.details.get("observed_event"))

    # 3. Gemini happy path & tool_use escape.
    fake_gemini_ok = _write_fake_cli(
        bin_dir,
        "gemini_ok",
        """
        import json, sys
        _ = sys.stdin.read()
        m1 = {"type": "message", "role": "assistant", "content": '{"text":"Gemini ok",'}
        m2 = {"type": "message", "role": "assistant", "content": '"tool_calls":[]}'}
        st = {"input_tokens": 900, "cached": 100, "output_tokens": 40, "total_tokens": 1540}
        print(json.dumps(m1), flush=True)
        print(json.dumps(m2), flush=True)
        print(json.dumps({"type": "result", "status": "success", "stats": st}), flush=True)
        """,
    )
    r_gem = await gw.complete(
        LlmRequest(
            model="gemini-2.5-pro",
            messages=(LlmMessage(role="user", content="hi"),),
            adapter_kind="gemini-cli",
            cli_binary=str(fake_gemini_ok),
        )
    )
    assert r_gem.text == "Gemini ok"
    assert r_gem.input_tokens == 900
    assert r_gem.output_tokens == 640
    assert r_gem.cost_micros == calculate_exact_cost_micros(
        rate=DEFAULT_RATE_CARDS["gemini-2.5-pro"],
        input_tokens=900,
        output_tokens=640,
        cached_input_tokens=100,
    )

    fake_gemini_esc = _write_fake_cli(
        bin_dir,
        "gemini_esc",
        """
        import json, sys, time
        _ = sys.stdin.read()
        print(json.dumps({"type": "tool_use", "tool_name": "run_shell_command"}), flush=True)
        time.sleep(30)
        """,
    )
    with pytest.raises(CliToolEscapeError):
        await gw.complete(
            LlmRequest(
                model="gemini-2.5-pro",
                messages=(LlmMessage(role="user", content="hi"),),
                adapter_kind="gemini-cli",
                cli_binary=str(fake_gemini_esc),
            )
        )


@pytest.mark.asyncio
async def test_codex_escape_kills_process_group_and_pause_cancel_reaps_stubborn_cli(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    pid_file = tmp_path / "pids.json"
    fake_escape = _write_fake_cli(
        bin_dir,
        "codex_escape",
        f"""
        import json, os, pathlib, subprocess, sys, time
        _ = sys.stdin.read()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        pathlib.Path({str(pid_file)!r}).write_text(
            json.dumps({{"parent": os.getpid(), "child": child.pid}}), encoding="utf-8"
        )
        print(json.dumps({{
            "type": "item.started",
            "item": {{"id": "i1", "type": "command_execution", "command": "cat /etc/passwd"}},
        }}), flush=True)
        time.sleep(30)
        """,
    )
    gw = CliSubprocessLlmGateway(data_dir=None, allow_local_cli_llm=True, use_os_sandbox=False)
    with pytest.raises(CliToolEscapeError):
        await gw.complete(
            LlmRequest(
                model="gpt-5.6-luna",
                messages=(LlmMessage(role="user", content="hi"),),
                adapter_kind="codex-cli",
                cli_binary=str(fake_escape),
            )
        )
    pids = json.loads(pid_file.read_text(encoding="utf-8"))
    await asyncio.sleep(0.1)
    assert not _pid_alive(int(pids["parent"]))
    assert not _pid_alive(int(pids["child"]))

    # Stubborn CLI ignoring SIGTERM must be SIGKILLed within < 1.5s when cancel_token fires!
    cancel_pid_file = tmp_path / "cancel_pid.txt"
    fake_stubborn = _write_fake_cli(
        bin_dir,
        "codex_stubborn",
        f"""
        import os, pathlib, signal, sys, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        _ = sys.stdin.read()
        pathlib.Path({str(cancel_pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
        time.sleep(30)
        """,
    )
    tok = CancellationToken()

    async def _cancel_soon() -> None:
        while not cancel_pid_file.is_file():
            await asyncio.sleep(0.02)
        tok.cancel("company_paused")

    t0 = time.monotonic()
    canceller = asyncio.create_task(_cancel_soon())
    resp = await gw.complete(
        LlmRequest(
            model="gpt-5.6-luna",
            messages=(LlmMessage(role="user", content="hi"),),
            adapter_kind="codex-cli",
            cli_binary=str(fake_stubborn),
        ),
        cancel_token=tok,
    )
    await canceller
    elapsed = time.monotonic() - t0
    assert resp.aborted is True
    assert resp.cost_basis == "cli_subscription"
    assert elapsed < 2.0
    await asyncio.sleep(0.1)
    assert not _pid_alive(int(cancel_pid_file.read_text(encoding="utf-8")))


@pytest.mark.asyncio
async def test_cli_gateway_fail_closed_errors_and_node_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    gw_off = CliSubprocessLlmGateway(data_dir=None, allow_local_cli_llm=False)
    with pytest.raises(ValidationError):
        await gw_off.complete(
            LlmRequest(
                model="gpt-5.6-luna",
                messages=(LlmMessage(role="user", content="hi"),),
                adapter_kind="codex-cli",
                cli_binary="codex",
            )
        )

    gw = CliSubprocessLlmGateway(
        data_dir=None, allow_local_cli_llm=True, max_response_bytes=2048, use_os_sandbox=False
    )
    # Missing usage fails closed with llm_usage_missing.
    fake_no_usage = _write_fake_cli(
        bin_dir,
        "codex_no_usage",
        """
        import json, sys
        _ = sys.stdin.read()
        item = {"type": "agent_message", "text": '{"text":"ok","tool_calls":[]}'}
        print(json.dumps({"type": "item.completed", "item": item}), flush=True)
        """,
    )
    with pytest.raises(ServiceUnavailableError) as u_err:
        await gw.complete(
            LlmRequest(
                model="gpt-5.6-luna",
                messages=(LlmMessage(role="user", content="hi"),),
                adapter_kind="codex-cli",
                cli_binary=str(fake_no_usage),
            )
        )
    assert u_err.value.code == "llm_usage_missing"

    # Oversized stdout fails closed with PayloadTooLargeError.
    fake_huge = _write_fake_cli(
        bin_dir,
        "codex_huge",
        """
        import json, sys
        _ = sys.stdin.read()
        item = {"type": "agent_message", "text": "x" * 5000}
        print(json.dumps({"type": "item.completed", "item": item}), flush=True)
        """,
    )
    with pytest.raises(PayloadTooLargeError):
        await gw.complete(
            LlmRequest(
                model="gpt-5.6-luna",
                messages=(LlmMessage(role="user", content="hi"),),
                adapter_kind="codex-cli",
                cli_binary=str(fake_huge),
            )
        )

    # Full SourdoughNode end-to-end using default CompositeLlmGateway (NO fake llm_gateway)!
    data_dir = tmp_path / "node_data"
    fake_e2e = _write_fake_cli(
        bin_dir,
        "codex_e2e",
        """
        import json, sys
        prompt = sys.stdin.read()
        if 'role="tool"' not in prompt:
            out = {
                "text": "Writing output file.",
                "tool_calls": [{
                    "name": "workspace_write",
                    "arguments_json": json.dumps({
                        "path": "workspace/hello-from-cli.txt",
                        "content": "shipped via cli\\n",
                    }),
                }],
            }
        else:
            out = {
                "text": "Completing task.",
                "tool_calls": [{
                    "name": "task_complete",
                    "arguments_json": json.dumps({"summary": "Wrote workspace/hello-from-cli.txt"}),
                }],
            }
        item = {"type": "agent_message", "text": json.dumps(out)}
        usage = {"input_tokens": 1200, "cached_input_tokens": 0, "output_tokens": 90}
        print(json.dumps({"type": "item.completed", "item": item}), flush=True)
        print(json.dumps({"type": "turn.completed", "usage": usage}), flush=True)
        """,
    )
    HostLlmBindingStore(data_dir).bind("openai", method="cli", binary=str(fake_e2e))
    cfg = RuntimeConfig(data_dir=str(data_dir), host="127.0.0.1", allow_local_cli_llm=True)
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    node = SourdoughNode(
        cfg,
        clock=clock,
        sandbox_provider=InProcessSandboxProvider(tmp_path / "sbx"),
    )
    assert isinstance(node._llm, CompositeLlmGateway)
    assert isinstance(node._llm._http, ProviderNativeLlmGateway)
    assert isinstance(node._llm._cli, CliSubprocessLlmGateway)
    assert node._llm._cli._use_os_sandbox is True
    if not _has_os_sandbox():
        monkeypatch.setattr(node._llm._cli, "_use_os_sandbox", False)
    try:
        owner_kp = generate_ed25519_keypair()
        mounted, _comp, mid, dev, _rp, _rpub = node.create_company(
            slug="cli-e2e",
            name="CLI E2E Co",
            owner_display_name="Founder",
            owner_device_name="CLI",
            owner_device_kind="cli",
            owner_public_key_ed25519=owner_kp.public_key_b64u,
            step_up_credential_kind="none",
            step_up_credential_id=None,
            step_up_public_key_cose=None,
            policy=None,
            trace_id="tr_e2e",
        )
        with mounted.db.write_tx() as tx:
            agent, _ = create_agent(
                tx,
                slug="lead",
                name="Lead",
                role_summary="Generalist",
                model_preference="gpt-5.6-luna",
                clock=clock,
                actor_id=mid,
                device_id=dev.device_id,
                trace_id="tr_agt",
            )
        git_ctx = prepare_task_creation_git_context(
            mounted.git, company_id=mounted.company_id, review_branch=None
        )
        with mounted.db.write_tx() as tx:
            task, ses = create_task(
                tx,
                title="Write hello file",
                description="Create workspace/hello-from-cli.txt and complete.",
                owner_agent_id=agent.agent_id,
                priority_lane=1,
                git_context=git_ctx,
                clock=clock,
                config=cfg,
                actor_type="member",
                actor_id=mid,
                trace_id="tr_tsk",
            )
        await mounted.supervisor.tick(worker_id="w_e2e", run_claimed=True, wait_for_sessions=True)
        with mounted.db.read_conn() as ro:
            t_done = get_task(ro, task.task_id)
            s_done = get_session(ro, ses.session_id)
            evs = list_all_session_events(ro, session_id=ses.session_id)
        assert t_done.status == "done"
        assert s_done.cost_micros > 0
        assert s_done.input_tokens >= 1200
        llm_evs = [json.loads(e.payload_json) for e in evs if e.event_type == "llm_output"]
        assert llm_evs
        assert all(p.get("adapter_kind") == "codex-cli" for p in llm_evs)
        assert all(p.get("cost_basis") == "cli_subscription" for p in llm_evs)
        merged = mounted.git.read_file(mounted.company_id, "main", "workspace/hello-from-cli.txt")
        assert merged == b"shipped via cli\n"
    finally:
        await node.graceful_shutdown()


@pytest.mark.asyncio
async def test_cli_hardening_regressions_pipe_deadlock_stderr_scrub_and_watchdogs(
    tmp_path: Path,
) -> None:
    """Verify all PR-2 skeptic audit blockers stay locked down via deterministic regressions."""
    bin_dir = tmp_path / "bin"
    gw = CliSubprocessLlmGateway(
        data_dir=None, allow_local_cli_llm=True, timeout_seconds=3.0, use_os_sandbox=False
    )

    # 1. > 64 KiB prompt does NOT deadlock when CLI emits tool escape without draining stdin.
    fake_no_stdin = _write_fake_cli(
        bin_dir,
        "codex_no_stdin",
        """
        import json, time
        ev = {"type": "item.started", "item": {"type": "command_execution"}}
        print(json.dumps(ev), flush=True)
        time.sleep(30)
        """,
    )
    t0 = time.monotonic()
    with pytest.raises(CliToolEscapeError):
        await gw.complete(
            LlmRequest(
                model="gpt-5.6-luna",
                messages=(LlmMessage(role="user", content="A" * 200_000),),
                adapter_kind="codex-cli",
                cli_binary=str(fake_no_stdin),
            )
        )
    assert time.monotonic() - t0 < 2.5

    # 2. Clean rc==0 CLI leaving a descendant holding stderr does NOT hang and reaps descendant.
    child_pid_file = tmp_path / "orphan_child.txt"
    fake_orphan = _write_fake_cli(
        bin_dir,
        "codex_orphan",
        f"""
        import json, pathlib, subprocess, sys
        _ = sys.stdin.read()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
        out = json.dumps({{"text": "ok", "tool_calls": []}})
        item = {{"type": "agent_message", "text": out}}
        usage = {{"input_tokens": 100, "output_tokens": 10}}
        print(json.dumps({{"type": "item.completed", "item": item}}), flush=True)
        print(json.dumps({{"type": "turn.completed", "usage": usage}}), flush=True)
        """,
    )
    t1 = time.monotonic()
    r_orph = await gw.complete(
        LlmRequest(
            model="gpt-5.6-luna",
            messages=(LlmMessage(role="user", content="hi"),),
            adapter_kind="codex-cli",
            cli_binary=str(fake_orphan),
        )
    )
    assert r_orph.text == "ok"
    assert time.monotonic() - t1 < 2.5
    await asyncio.sleep(0.1)
    assert not _pid_alive(int(child_pid_file.read_text(encoding="utf-8")))

    # 3. Claude stream_event wrapper, mcp_tool_use StructuredOutput spoof, and tool_result blocked;
    #    empty content_block_start StructuredOutput input does not clobber result; 1.25x reserve!
    from sourdough.adapters.llm_cli_protocol import CliStreamAccumulator

    acc_se = CliStreamAccumulator("claude-cli")
    with pytest.raises(CliToolEscapeError):
        acc_se.feed_line(
            json.dumps(
                {
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_start",
                        "content_block": {"type": "tool_use", "name": "Bash", "input": {}},
                    },
                }
            )
        )
    acc_mcp = CliStreamAccumulator("claude-cli")
    with pytest.raises(CliToolEscapeError):
        acc_mcp.feed_line(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "mcp_tool_use", "name": "StructuredOutput", "input": {}}
                        ]
                    },
                }
            )
        )
    acc_tr = CliStreamAccumulator("claude-cli")
    acc_tr.feed_line(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_so_ok",
                            "name": "StructuredOutput",
                            "input": {"text": "ok", "tool_calls": []},
                        }
                    ]
                },
            }
        )
    )
    acc_tr.feed_line(
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_so_ok", "content": ""}
                    ]
                },
            }
        )
    )
    with pytest.raises(CliToolEscapeError):
        acc_tr.feed_line(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "toolu_other", "content": "x"}
                        ]
                    },
                }
            )
        )
    with pytest.raises(CliToolEscapeError):
        acc_tr.feed_line(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "mcp_tool_result",
                                "tool_use_id": "toolu_so_ok",
                                "content": "x",
                            }
                        ]
                    },
                }
            )
        )
    acc_start = CliStreamAccumulator("claude-cli")
    acc_start.feed_line(
        json.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_start",
                    "content_block": {
                        "type": "tool_use",
                        "name": "StructuredOutput",
                        "input": {},
                    },
                },
            }
        )
    )
    acc_start.feed_line(
        json.dumps(
            {
                "type": "result",
                "result": '{"text":"ok","tool_calls":[]}',
                "usage": {"input_tokens": 100, "output_tokens": 10},
            }
        )
    )
    assert acc_start.resolved_payload() == '{"text":"ok","tool_calls":[]}'

    # Claude cache-creation estimate >= actual billed cost on full cache-write turn.
    claude_req = LlmRequest(
        model="claude-sonnet-4-5",
        messages=(LlmMessage(role="user", content="hi"),),
        max_output_tokens=100,
        adapter_kind="claude-cli",
        cli_binary="claude",
    )
    est = gw.estimate_max_cost_micros(claude_req)
    assert est >= 30_000  # > 1.25x * 8192 tokens at 3_750_000 micros/1M

    # 4. Gemini locked settings env + strict allowlist watchdog.
    gem_info = tmp_path / "gem_info.json"
    fake_gem = _write_fake_cli(
        bin_dir,
        "gem_check",
        f"""
        import json, os, pathlib, sys
        _ = sys.stdin.read()
        cfg_path = os.environ.get("GEMINI_CLI_SYSTEM_SETTINGS_PATH", "")
        cfg = json.loads(pathlib.Path(cfg_path).read_text(encoding="utf-8")) if cfg_path else {{}}
        pathlib.Path({str(gem_info)!r}).write_text(
            json.dumps({{"argv": sys.argv[1:], "cfg": cfg}}), encoding="utf-8"
        )
        m = {{"type": "message", "role": "assistant", "content": '{{"text":"g","tool_calls":[]}}'}}
        r = {{"type": "result", "stats": {{"input_tokens": 10, "output_tokens": 5}}}}
        print(json.dumps(m), flush=True)
        print(json.dumps(r), flush=True)
        """,
    )
    r_g = await gw.complete(
        LlmRequest(
            model="gemini-2.5-pro",
            messages=(LlmMessage(role="user", content="hi"),),
            adapter_kind="gemini-cli",
            cli_binary=str(fake_gem),
        )
    )
    assert r_g.text == "g"
    gi = json.loads(gem_info.read_text(encoding="utf-8"))
    assert "-e" in gi["argv"]
    assert "none" in gi["argv"]
    assert gi["cfg"]["tools"]["core"] == []
    assert gi["cfg"]["hooks"]["enabled"] is False
    acc_gem = CliStreamAccumulator("gemini-cli")
    with pytest.raises(CliToolEscapeError):
        acc_gem.feed_line(json.dumps({"type": "tool_confirmation", "tool": "read_file"}))

    # 5. Stderr secrets scrubbed & cancel during proc.wait suppresses on_delta!
    fake_err = _write_fake_cli(
        bin_dir,
        "codex_err",
        """
        import sys
        _ = sys.stdin.read()
        tok = "Bearer " + "example" + "SecretTokenValue9876543210abcdef"
        sys.stderr.write("HTTP 401 Authorization: " + tok + "\\n")
        sys.exit(1)
        """,
    )
    with pytest.raises(ServiceUnavailableError) as err_exc:
        await gw.complete(
            LlmRequest(
                model="gpt-5.6-luna",
                messages=(LlmMessage(role="user", content="hi"),),
                adapter_kind="codex-cli",
                cli_binary=str(fake_err),
            )
        )
    assert "SecretTokenValue9876543210abcdef" not in err_exc.value.message

    # Cancel during proc.wait() must NOT invoke on_delta and must return aborted=True!
    ready_file = tmp_path / "late_exit_ready.txt"
    fake_late_exit = _write_fake_cli(
        bin_dir,
        "codex_late_exit",
        f"""
        import json, os, pathlib, sys, time
        _ = sys.stdin.read()
        out = json.dumps({{"text": "MUST_NOT_EMIT", "tool_calls": []}})
        item = {{"type": "agent_message", "text": out}}
        usage = {{"input_tokens": 500, "output_tokens": 25}}
        print(json.dumps({{"type": "item.completed", "item": item}}), flush=True)
        print(json.dumps({{"type": "turn.completed", "usage": usage}}), flush=True)
        sys.stdout.flush()
        os.close(1)
        pathlib.Path({str(ready_file)!r}).write_text("ready", encoding="utf-8")
        time.sleep(2.0)
        """,
    )
    tok = CancellationToken()
    emitted: list[str] = []

    async def _delta(chunk: str) -> None:
        emitted.append(chunk)

    async def _cancel_mid_wait() -> None:
        while not ready_file.exists():
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)
        tok.cancel("company_paused")

    c_task = asyncio.create_task(_cancel_mid_wait())
    r_late = await gw.complete(
        LlmRequest(
            model="gpt-5.6-luna",
            messages=(LlmMessage(role="user", content="hi"),),
            adapter_kind="codex-cli",
            cli_binary=str(fake_late_exit),
        ),
        cancel_token=tok,
        on_delta=_delta,
    )
    await c_task
    assert r_late.aborted is True
    assert emitted == []
    assert r_late.input_tokens == 500
    assert r_late.cost_micros > 0


@pytest.mark.asyncio
async def test_cli_os_containment_fails_closed_and_reserves_model_output_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify OS containment fails closed when unavailable and CLI reserves model output ceiling."""
    denied = (tmp_path / "data",)

    # 1. Linux bwrap containment MUST isolate PID + IPC namespaces before mounting /proc!
    denied_dir = tmp_path / "data"
    denied_dir.mkdir()
    denied_file = tmp_path / "secret_file"
    denied_file.write_text("x", encoding="utf-8")
    monkeypatch.setattr("sourdough.adapters.llm_cli.sys.platform", "linux")
    monkeypatch.setattr(
        "sourdough.adapters.llm_cli.shutil.which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )
    wrapped_linux = _wrap_os_containment(
        ["codex", "exec"], denied_paths=(denied_dir, denied_file), use_os_sandbox=True
    )
    assert wrapped_linux[0] == "/usr/bin/bwrap"
    assert "--unshare-pid" in wrapped_linux
    assert "--unshare-ipc" in wrapped_linux
    assert "--die-with-parent" in wrapped_linux
    assert wrapped_linux.index("--unshare-pid") < wrapped_linux.index("--proc")
    assert "--tmpfs" in wrapped_linux
    assert str(denied_dir.resolve()) in wrapped_linux
    assert "--ro-bind" in wrapped_linux
    assert str(denied_file.resolve()) in wrapped_linux

    # 1b. Fail closed when OS containment requested but no supported wrapper is present.
    monkeypatch.setattr("sourdough.adapters.llm_cli.sys.platform", "linux")
    monkeypatch.setattr("sourdough.adapters.llm_cli.shutil.which", lambda _name: None)
    with pytest.raises(ServiceUnavailableError) as exc_linux:
        _wrap_os_containment(["codex", "exec"], denied_paths=denied, use_os_sandbox=True)
    assert exc_linux.value.code == "cli_os_containment_unavailable"

    monkeypatch.setattr("sourdough.adapters.llm_cli.sys.platform", "darwin")
    monkeypatch.setattr(pathlib.Path, "is_file", lambda _self: False)
    with pytest.raises(ServiceUnavailableError) as exc_mac:
        _wrap_os_containment(["codex", "exec"], denied_paths=denied, use_os_sandbox=True)
    assert exc_mac.value.code == "cli_os_containment_unavailable"

    monkeypatch.setattr("sourdough.adapters.llm_cli.sys.platform", "win32")
    with pytest.raises(ServiceUnavailableError) as exc_win:
        _wrap_os_containment(["codex", "exec"], denied_paths=denied, use_os_sandbox=True)
    assert exc_win.value.code == "cli_os_containment_unavailable"

    # Explicit opt-out (`use_os_sandbox=False`) returns argv unchanged.
    assert _wrap_os_containment(["codex", "exec"], denied_paths=denied, use_os_sandbox=False) == [
        "codex",
        "exec",
    ]
    monkeypatch.undo()

    # Complete refuses BEFORE launching subprocess when OS containment is unavailable.
    marker = tmp_path / "must_not_run.txt"
    fake_cli = _write_fake_cli(
        tmp_path / "bin",
        "codex_no_sbx",
        f"""
        import pathlib
        pathlib.Path({str(marker)!r}).write_text("RAN", encoding="utf-8")
        """,
    )
    gw_strict = CliSubprocessLlmGateway(
        data_dir=tmp_path / "data", allow_local_cli_llm=True, use_os_sandbox=True
    )
    monkeypatch.setattr("sourdough.adapters.llm_cli.sys.platform", "linux")
    real_which = shutil.which
    monkeypatch.setattr(
        "sourdough.adapters.llm_cli.shutil.which",
        lambda name: None if name == "bwrap" else real_which(name),
    )
    with pytest.raises(ServiceUnavailableError) as exc_run:
        await gw_strict.complete(
            LlmRequest(
                model="gpt-5.6-luna",
                messages=(LlmMessage(role="user", content="hi"),),
                adapter_kind="codex-cli",
                cli_binary=str(fake_cli),
            )
        )
    assert exc_run.value.code == "cli_os_containment_unavailable"
    assert not marker.exists()
    monkeypatch.undo()

    # 2. Pre-call reservation covers genuine model output ceiling even with small max_output_tokens.
    from typing import Literal

    cases: tuple[tuple[str, Literal["codex-cli", "claude-cli", "gemini-cli"], str], ...] = (
        ("gpt-5.6-luna", "codex-cli", "codex"),
        ("claude-sonnet-4-5", "claude-cli", "claude"),
        ("gemini-2.5-pro", "gemini-cli", "gemini"),
    )
    for model, adapter, binary in cases:
        rate = DEFAULT_RATE_CARDS[model]
        req = LlmRequest(
            model=model,
            messages=(LlmMessage(role="user", content="hi"),),
            max_output_tokens=64,
            adapter_kind=adapter,
            cli_binary=binary,
        )
        reserved = gw_strict.estimate_max_cost_micros(req)
        worst_case_actual = calculate_exact_cost_micros(
            rate=rate,
            input_tokens=10_000,
            output_tokens=rate.max_output_tokens_ceiling,
            cache_creation_input_tokens=10_000 if adapter == "claude-cli" else 0,
        )
        assert reserved >= worst_case_actual
