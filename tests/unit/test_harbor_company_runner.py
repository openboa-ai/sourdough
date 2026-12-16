"""Offline `$0` tests for `scripts/harbor_company_runner.py` MergeGate, review, and settlement."""

from __future__ import annotations

import asyncio
import json
import re
import signal
import socket
from typing import TYPE_CHECKING

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from scripts.harbor_company_runner import (
    HarborRunnerConfig,
    _verify_mcp_merge_response,
    run_company_trial,
)

if TYPE_CHECKING:
    import pathlib


class _FakeBridgeServer:
    """In-process authenticated loopback server mimicking `SourdoughHarborAgent`'s bridge."""

    def __init__(self, *, token: str, work_dir: pathlib.Path, mode: str = "critique_then_approve"):
        self.token = token
        self.work_dir = work_dir
        self.mode = mode
        self.uploaded: dict[str, str] = {}
        self.uploaded_toml: dict[str, dict[str, object]] = {}
        self.exec_calls: list[dict[str, object]] = []
        self.builder_turns = 0
        self.review_turns = 0
        self.cleared_deliverable_count = 0
        self.kill_commands: list[str] = []
        self.session_started = asyncio.Event()
        self.remote_killed = asyncio.Event()
        self._sock: socket.socket | None = None
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[None] | None = None
        self.url = ""

    async def _handle_exec(self, body: dict[str, object]) -> dict[str, object]:
        self.exec_calls.append(body)
        cmd = str(body.get("command") or "")
        if "command -v codex" in cmd and "sha256sum" in cmd:
            return {
                "return_code": 0,
                "stdout": f"/opt/codex/bin/codex\t{'a' * 64}\t/opt/codex/bin/node\t{'b' * 64}\n",
                "stderr": "",
            }
        if "sha256sum -c --status -" in cmd:
            env = body.get("env")
            assert isinstance(env, dict)
            assert "SOURDOUGH_MCP_TOKEN" not in env
            if self.mode == "tampered_reviewer_binary":
                return {"return_code": 1, "stdout": "", "stderr": "checksum mismatch"}
            return {"return_code": 0, "stdout": "", "stderr": ""}
        if cmd.startswith("mkdir -p -m 700 /tmp/sourdough-home-"):
            assert "[ ! -L " in cmd
            return {"return_code": 0, "stdout": "", "stderr": ""}
        if cmd.startswith("rm -f /tmp/sourdough-deliverable/deliverable.md"):
            self.uploaded.pop("/tmp/sourdough-deliverable/deliverable.md", None)
            self.cleared_deliverable_count += 1
            return {"return_code": 0, "stdout": "", "stderr": ""}
        if 'kill -"$sig"' in cmd and "/tmp/sourdough-pid-" in cmd:
            self.kill_commands.append(cmd)
            self.remote_killed.set()
            return {"return_code": 0, "stdout": "", "stderr": ""}
        if self.mode == "bridge_500":
            raise HTTPException(status_code=500, detail="simulated bridge failure")
        return await self._simulate_codex_exec(body)

    def _build_app(self) -> FastAPI:
        app = FastAPI()

        def _check(auth: str | None) -> None:
            if auth != f"Bearer {self.token}":
                raise HTTPException(status_code=401, detail="unauthorized")

        @app.post("/upload_text")
        async def _upload(
            request: Request, authorization: str | None = Header(default=None)
        ) -> dict[str, bool]:
            _check(authorization)
            body = await request.json()
            self.uploaded[str(body["remote_path"])] = str(body["content"])
            return {"ok": True}

        @app.post("/upload_toml")
        async def _upload_toml(
            request: Request, authorization: str | None = Header(default=None)
        ) -> dict[str, bool]:
            _check(authorization)
            body = await request.json()
            cfg = body["config"]
            assert isinstance(cfg, dict)
            self.uploaded_toml[str(body["remote_path"])] = cfg
            return {"ok": True}

        @app.post("/download_text")
        async def _download(
            request: Request, authorization: str | None = Header(default=None)
        ) -> dict[str, object]:
            _check(authorization)
            body = await request.json()
            path = str(body["remote_path"])
            if path in self.uploaded:
                return {"exists": True, "content": self.uploaded[path]}
            return {"exists": False}

        @app.post("/exec")
        async def _exec(
            request: Request, authorization: str | None = Header(default=None)
        ) -> dict[str, object]:
            _check(authorization)
            return await self._handle_exec(await request.json())

        return app

    async def _call_mcp(
        self, *, mcp_url: str, mcp_token: str, tool_name: str, arguments: dict[str, object]
    ) -> dict[str, object]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                mcp_url,
                headers={"Authorization": f"Bearer {mcp_token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                },
            )
            resp.raise_for_status()
            parsed = resp.json()
            assert isinstance(parsed, dict)
            return parsed

    def _extract_codex_mcp_url(self, codex_home: str) -> tuple[str, dict[str, object]]:
        parsed = self.uploaded_toml[f"{codex_home.rstrip('/')}/config.toml"]
        mcp_servers = parsed["mcp_servers"]
        assert isinstance(mcp_servers, dict)
        sd_cfg = mcp_servers["sourdough"]
        assert isinstance(sd_cfg, dict)
        return str(sd_cfg["url"]), parsed

    async def _simulate_codex_exec(self, body: dict[str, object]) -> dict[str, object]:
        env = body.get("env")
        assert isinstance(env, dict)
        mcp_token = str(env["SOURDOUGH_MCP_TOKEN"])
        codex_home = str(env["CODEX_HOME"])
        mcp_url, parsed_cfg = self._extract_codex_mcp_url(codex_home)
        mcp_servers = parsed_cfg["mcp_servers"]
        assert isinstance(mcp_servers, dict)

        cmd = str(body["command"])
        prompt_match = re.search(r"< (/tmp/sourdough-prompt-\S+\.txt)", cmd)
        assert prompt_match is not None
        prompt_text = self.uploaded[prompt_match.group(1)]

        if "MODE: review" in prompt_text:
            assert set(mcp_servers.keys()) == {"sourdough"}
            assert parsed_cfg.get("sandbox_mode") == "read-only"
            assert parsed_cfg.get("approval_policy") == "never"
            feats = parsed_cfg.get("features")
            assert isinstance(feats, dict)
            assert feats.get("use_legacy_landlock") is True
            assert codex_home.startswith("/tmp/sourdough-home-")
            assert "nvm.sh" not in cmd
            assert "--dangerously-bypass-approvals-and-sandbox" not in cmd
            assert "--dangerously-bypass-hook-trust" not in cmd
            assert "--sandbox read-only" in cmd
            assert "/opt/codex/bin/codex exec" in cmd
            assert str(env.get("HOME", "")).startswith("/tmp/sourdough-home-")
            assert str(env.get("PATH", "")).startswith("/opt/codex/bin:/usr/local/sbin:")
            assert env.get("NODE_OPTIONS") == ""
            assert env.get("NODE_PATH") == ""
            return await self._simulate_review_turn(mcp_url, mcp_token, prompt_text)
        assert "erp" in mcp_servers
        return await self._simulate_builder_turn(mcp_url, mcp_token, prompt_text)

    async def _simulate_builder_turn(
        self, mcp_url: str, mcp_token: str, prompt_text: str
    ) -> dict[str, object]:
        self.builder_turns += 1
        if self.mode == "hang_until_killed":
            self.session_started.set()
            await asyncio.wait_for(self.remote_killed.wait(), timeout=10.0)
            return {"return_code": -15, "stdout": "", "stderr": "terminated by kill_session"}
        if self.mode == "nonzero_then_timeout":
            rc = 1 if self.builder_turns == 1 else 124
            stdout = json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 500, "cached_input_tokens": 50, "output_tokens": 25},
                }
            )
            return {"return_code": rc, "stdout": stdout, "stderr": f"simulated failure rc={rc}"}

        seq_match = re.search(r"LATEST_UPDATE_SEQ: (\d+)", prompt_text)
        assert seq_match is not None
        seq = int(seq_match.group(1))
        if self.builder_turns == 1:
            self.uploaded["/tmp/sourdough-deliverable/deliverable.md"] = "Draft v1 (missing check)."
            summary = "Initial v1 attempt."
        else:
            assert "Independent Clean-Room Review Findings" in prompt_text
            assert "Fix calculation bug" in prompt_text
            assert "/tmp/sourdough-deliverable/deliverable.md" not in self.uploaded
            self.uploaded["/tmp/sourdough-deliverable/deliverable.md"] = "Fixed v2 verified."
            summary = "Fixed calculation bug per clean-room review."
        await self._call_mcp(
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            tool_name="sourdough_submit",
            arguments={"summary": summary, "expected_update_seq": seq},
        )
        # Simulate brief Codex post-submit tail delay so wait_idle() settlement is exercised.
        if self.mode == "always_reject" and self.builder_turns == 2:
            await asyncio.sleep(0.35)
        stdout = "\n".join(
            [
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {
                            "input_tokens": 1000,
                            "cached_input_tokens": 200,
                            "output_tokens": 100,
                        },
                    }
                ),
                json.dumps({"item": {"type": "agent_message", "text": summary}}),
            ]
        )
        return {"return_code": 0, "stdout": stdout, "stderr": ""}

    async def _simulate_review_turn(
        self, mcp_url: str, mcp_token: str, prompt_text: str
    ) -> dict[str, object]:
        self.review_turns += 1
        deliv_text = self.uploaded["/tmp/sourdough-review/deliverable.md"]
        # Regression check: internal Sourdough task IDs must never pollute deliverable.md.
        assert "tsk_" not in deliv_text
        if self.mode == "review_opens_proposal":
            await self._call_mcp(
                mcp_url=mcp_url,
                mcp_token=mcp_token,
                tool_name="sourdough_request_decision",
                arguments={"title": "Need founder input", "summary": "Ambiguous spec"},
            )
            return {"return_code": 0, "stdout": "", "stderr": ""}

        assert "{sha}" not in prompt_text
        shas = re.findall(r"reviewed_sha='([0-9a-f]{40})'", prompt_text)
        assert len(shas) >= 2
        assert len(set(shas)) == 1
        reviewed_sha = shas[0]
        assert f"reviewed_sha='{reviewed_sha}', outcome='approved'" in prompt_text
        assert f"reviewed_sha='{reviewed_sha}', outcome='changes_requested'" in prompt_text

        if self.mode == "always_reject" or (
            self.mode == "critique_then_approve" and self.review_turns == 1
        ):
            outcome = "changes_requested"
            severity = "critical"
            title = "Fix calculation bug"
            summary = "Draft v1 missed validation requirement; recalculate and re-verify."
        else:
            outcome = "approved"
            severity = "info"
            title = "Verified clean"
            summary = "All requirements verified passing against live container state."

        await self._call_mcp(
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            tool_name="sourdough_record_finding",
            arguments={
                "severity": severity,
                "title": title,
                "summary": summary,
                "reviewed_sha": reviewed_sha,
                "outcome": outcome,
            },
        )
        stdout = json.dumps(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 600,
                    "cached_input_tokens": 100,
                    "output_tokens": 50,
                },
            }
        )
        return {"return_code": 0, "stdout": stdout, "stderr": ""}

    async def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(0.0)
        sock.listen(32)
        self._sock = sock
        port = int(sock.getsockname()[1])
        self.url = f"http://127.0.0.1:{port}"
        cfg = uvicorn.Config(
            self._build_app(),
            host="127.0.0.1",
            port=port,
            log_level="error",
            lifespan="off",
        )
        self._server = uvicorn.Server(cfg)
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        while not self._server.started:
            await asyncio.sleep(0.01)

    async def close(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await asyncio.wait_for(self._task, timeout=5.0)
        if self._sock is not None:
            self._sock.close()


def test_verify_mcp_merge_response_rejects_errors_and_non_merged_status() -> None:
    ok_merged, _ = _verify_mcp_merge_response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"isError": False, "structuredContent": {"status": "merged"}},
        }
    )
    assert ok_merged is True
    ok_err, _ = _verify_mcp_merge_response(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "denied"}}
    )
    assert ok_err is False
    ok_tool_err, _ = _verify_mcp_merge_response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"isError": True, "structuredContent": {"error": "x"}},
        }
    )
    assert ok_tool_err is False
    ok_rejected, _ = _verify_mcp_merge_response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"isError": False, "structuredContent": {"status": "rejected"}},
        }
    )
    assert ok_rejected is False


@pytest.mark.asyncio
async def test_harbor_company_runner_peer_review_critique_fix_and_zero_cost_merge(
    tmp_path: pathlib.Path,
) -> None:
    bridge = _FakeBridgeServer(token="test-bridge-token", work_dir=tmp_path)
    await bridge.start()
    try:
        summary_path = tmp_path / "sourdough_summary.json"
        cfg = HarborRunnerConfig(
            instruction="Compute FY2024 FCF and verify ERP commitments.",
            model="gpt-5.6-luna",
            bridge_url=bridge.url,
            worker_bind_host="127.0.0.1",
            worker_advertise_host="127.0.0.1",
            logs_dir=str(tmp_path / "logs"),
            summary_path=str(summary_path),
            base_codex_config={
                "features": {"code_mode": False, "code_mode_host": False},
                "mcp_servers": {"erp": {"url": "http://erp:8000/mcp"}},
            },
            reasoning_effort="low",
            max_review_rounds=2,
            session_timeout_seconds=60,
            max_wall_seconds=60,
        )
        summary = await run_company_trial(cfg, bridge_token="test-bridge-token")
    finally:
        await bridge.close()

    assert summary["root_task_status"] == "done"
    assert isinstance(summary["rollback_sha"], str)
    assert len(summary["rollback_sha"]) == 40
    assert bridge.builder_turns == 2
    assert bridge.review_turns == 2
    assert bridge.cleared_deliverable_count == 2
    assert summary["builder_sessions"] == 3
    assert summary["review_sessions"] == 2
    assert summary["input_tokens"] == 3200
    assert summary["cached_input_tokens"] == 600
    assert summary["output_tokens"] == 300
    assert isinstance(summary["cost_micros"], int)
    assert summary["cost_micros"] > 0
    assert summary_path.is_file()
    persisted = json.loads(summary_path.read_text(encoding="utf-8"))
    assert persisted["root_task_status"] == "done"


@pytest.mark.asyncio
async def test_harbor_company_runner_review_cap_fails_closed_to_proposal_and_settles(
    tmp_path: pathlib.Path,
) -> None:
    bridge = _FakeBridgeServer(token="cap-bridge-token", work_dir=tmp_path, mode="always_reject")
    await bridge.start()
    try:
        cfg = HarborRunnerConfig(
            instruction="Verify exhausted review cap fails closed to a proposal and settles usage.",
            model="gpt-5.6-luna",
            bridge_url=bridge.url,
            worker_bind_host="127.0.0.1",
            worker_advertise_host="127.0.0.1",
            logs_dir=str(tmp_path / "logs"),
            summary_path=str(tmp_path / "summary.json"),
            base_codex_config={"mcp_servers": {"erp": {"url": "http://erp:8000/mcp"}}},
            dangerously_bypass_hook_trust=True,
            max_review_rounds=1,
            session_timeout_seconds=60,
            max_wall_seconds=60,
        )
        summary = await run_company_trial(cfg, bridge_token="cap-bridge-token")
    finally:
        await bridge.close()

    assert summary["root_task_status"] == "blocked_proposal"
    assert summary["rollback_sha"] is None
    assert bridge.review_turns == 1
    assert bridge.builder_turns == 2
    # Final builder turn slept 350ms post-submit; wait_idle() must capture ALL 3 sessions cleanly!
    assert summary["input_tokens"] == 2600
    assert isinstance(summary["cost_usd"], float)
    assert summary["cost_usd"] > 0


@pytest.mark.asyncio
async def test_harbor_company_runner_unpriced_model_preserves_tokens_and_null_cost(
    tmp_path: pathlib.Path,
) -> None:
    bridge = _FakeBridgeServer(token="unpriced-token", work_dir=tmp_path)
    await bridge.start()
    try:
        cfg = HarborRunnerConfig(
            instruction="Run with unpriced model and zero peer review rounds.",
            model="custom-unpriced-model-v1",
            bridge_url=bridge.url,
            worker_bind_host="127.0.0.1",
            worker_advertise_host="127.0.0.1",
            logs_dir=str(tmp_path / "logs"),
            summary_path=str(tmp_path / "summary.json"),
            base_codex_config={"mcp_servers": {"erp": {"url": "http://erp:8000/mcp"}}},
            max_review_rounds=0,
            session_timeout_seconds=60,
            max_wall_seconds=60,
        )
        summary = await run_company_trial(cfg, bridge_token="unpriced-token")
    finally:
        await bridge.close()

    assert summary["root_task_status"] == "done"
    assert summary["review_sessions"] == 0
    assert summary["input_tokens"] == 1000
    assert summary["cached_input_tokens"] == 200
    assert summary["output_tokens"] == 100
    assert summary["cost_micros"] is None
    assert summary["cost_usd"] is None


@pytest.mark.asyncio
async def test_harbor_company_runner_handles_nonzero_timeout_and_bridge_500_cleanly(
    tmp_path: pathlib.Path,
) -> None:
    for mode, expected_in in (("nonzero_then_timeout", 1000), ("bridge_500", 0)):
        sub = tmp_path / mode
        bridge = _FakeBridgeServer(token=f"tok-{mode}", work_dir=sub, mode=mode)
        await bridge.start()
        try:
            cfg = HarborRunnerConfig(
                instruction="Verify non-zero exit, timeout, and HTTP 500 settle cleanly.",
                model="gpt-5.6-luna",
                bridge_url=bridge.url,
                worker_bind_host="127.0.0.1",
                worker_advertise_host="127.0.0.1",
                logs_dir=str(sub / "logs"),
                summary_path=str(sub / "summary.json"),
                base_codex_config={"mcp_servers": {"erp": {"url": "http://erp:8000/mcp"}}},
                max_review_rounds=1,
                session_timeout_seconds=60,
                max_wall_seconds=60,
            )
            summary = await run_company_trial(cfg, bridge_token=f"tok-{mode}")
        finally:
            await bridge.close()

        assert summary["root_task_status"] == "failed"
        assert summary["input_tokens"] == expected_in


@pytest.mark.asyncio
async def test_harbor_company_runner_exits_promptly_when_review_child_blocks_on_proposal(
    tmp_path: pathlib.Path,
) -> None:
    bridge = _FakeBridgeServer(token="stall-token", work_dir=tmp_path, mode="review_opens_proposal")
    await bridge.start()
    try:
        cfg = HarborRunnerConfig(
            instruction="Verify review child opening a proposal exits immediately without hanging.",
            model="gpt-5.6-luna",
            bridge_url=bridge.url,
            worker_bind_host="127.0.0.1",
            worker_advertise_host="127.0.0.1",
            logs_dir=str(tmp_path / "logs"),
            summary_path=str(tmp_path / "summary.json"),
            base_codex_config={"mcp_servers": {"erp": {"url": "http://erp:8000/mcp"}}},
            max_review_rounds=1,
            session_timeout_seconds=60,
            max_wall_seconds=30,
        )
        summary = await run_company_trial(cfg, bridge_token="stall-token")
    finally:
        await bridge.close()

    assert summary["root_task_status"] == "waiting_children"
    assert summary.get("timed_out") is not True
    assert bridge.review_turns == 1


@pytest.mark.asyncio
async def test_harbor_company_runner_timeout_kills_remote_and_settles_unknown_cost(
    tmp_path: pathlib.Path,
) -> None:
    bridge = _FakeBridgeServer(token="timeout-token", work_dir=tmp_path, mode="hang_until_killed")
    await bridge.start()
    summary_path = tmp_path / "summary.json"
    try:
        cfg = HarborRunnerConfig(
            instruction="Verify wall-clock stop kills remote container process and settles cost.",
            model="gpt-5.6-luna",
            bridge_url=bridge.url,
            worker_bind_host="127.0.0.1",
            worker_advertise_host="127.0.0.1",
            logs_dir=str(tmp_path / "logs"),
            summary_path=str(summary_path),
            base_codex_config={"mcp_servers": {"erp": {"url": "http://erp:8000/mcp"}}},
            max_review_rounds=0,
            session_timeout_seconds=60,
            max_wall_seconds=60,
        )
        run_task = asyncio.create_task(run_company_trial(cfg, bridge_token="timeout-token"))
        await asyncio.wait_for(bridge.session_started.wait(), timeout=10.0)
        signal.raise_signal(signal.SIGTERM)
        summary = await asyncio.wait_for(run_task, timeout=15.0)
    finally:
        await bridge.close()

    assert summary.get("timed_out") is True
    assert len(bridge.kill_commands) == 1
    assert 'kill -"$sig" -"$p"' in bridge.kill_commands[0]
    assert " -- " not in bridge.kill_commands[0]
    assert summary["session_count"] == 1
    assert summary["completed_sessions"] == 1
    assert summary["cost_micros"] is None
    assert summary["cost_usd"] is None
    sessions = summary["sessions"]
    assert isinstance(sessions, list)
    assert len(sessions) == 1
    assert sessions[0]["status"] == "interrupted"
    persisted = json.loads(summary_path.read_text(encoding="utf-8"))
    assert persisted["timed_out"] is True
    assert persisted["completed_sessions"] == 1
    assert persisted["cost_usd"] is None
    assert persisted["sessions"][0]["status"] == "interrupted"


@pytest.mark.asyncio
async def test_harbor_company_runner_blocks_review_when_codex_binary_tampered(
    tmp_path: pathlib.Path,
) -> None:
    bridge = _FakeBridgeServer(
        token="tamper-token", work_dir=tmp_path, mode="tampered_reviewer_binary"
    )
    await bridge.start()
    try:
        cfg = HarborRunnerConfig(
            instruction="Verify review fails closed if builder tampers with Codex/Node binaries.",
            model="gpt-5.6-luna",
            bridge_url=bridge.url,
            worker_bind_host="127.0.0.1",
            worker_advertise_host="127.0.0.1",
            logs_dir=str(tmp_path / "logs"),
            summary_path=str(tmp_path / "summary.json"),
            base_codex_config={"mcp_servers": {"erp": {"url": "http://erp:8000/mcp"}}},
            max_review_rounds=1,
            session_timeout_seconds=60,
            max_wall_seconds=60,
        )
        summary = await run_company_trial(cfg, bridge_token="tamper-token")
    finally:
        await bridge.close()

    # Reviewer MUST fail closed on checksum mismatch without ever launching codex with MCP token.
    assert bridge.review_turns == 0
    sessions = summary["sessions"]
    assert isinstance(sessions, list)
    rev_sessions = [s for s in sessions if s["mode"] == "review"]
    assert len(rev_sessions) >= 1
    assert all(s["exit_code"] == 126 for s in rev_sessions)
