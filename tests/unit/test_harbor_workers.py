"""Offline `$0` unit tests for `scripts/harbor_workers.py` auth, config, sandbox, and kill paths."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
from typing import TYPE_CHECKING, Literal

import pytest
from scripts.harbor_workers import (
    HarborBridgeClient,
    HarborBridgeWorker,
    HarborRunnerConfig,
    HostCodexReviewWorker,
    build_host_review_argv,
    parse_and_log_output,
    sanitize_untrusted_text,
    stage_host_review_auth,
)

from sourdough.company.company import CompanyService
from sourdough.domain.clock import SystemClock
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.domain.types import WorkerSessionRequest, WorkerSessionResult
from sourdough.platform.containment import HostOsSandboxProvider
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber

if TYPE_CHECKING:
    from collections.abc import Mapping


def _make_cfg(tmp_path: pathlib.Path, **overrides: object) -> HarborRunnerConfig:
    base: dict[str, object] = {
        "instruction": "Verify deliverables.",
        "model": "gpt-5.6-luna",
        "bridge_url": "http://127.0.0.1:9999",
        "logs_dir": str(tmp_path / "logs"),
        "summary_path": str(tmp_path / "summary.json"),
        "base_codex_config": {
            "model_provider": "custom_openai",
            "model_providers": {
                "custom_openai": {"name": "Custom", "base_url": "https://api.test"}
            },
            "features": {"code_mode": False, "code_mode_only": False, "code_mode_host": False},
            "mcp_servers": {"erp": {"url": "http://erp:8000/mcp"}},
        },
        "reasoning_effort": "low",
        "reasoning_summary": "concise",
    }
    base.update(overrides)
    return HarborRunnerConfig.model_validate(base)


def _make_req(
    tmp_path: pathlib.Path,
    *,
    session_id: str = "ses_test_01",
    agent_id: str = "agt_reviewer",
    mode: str = "review",
    clone_dir: str | None = None,
) -> WorkerSessionRequest:
    valid_mode: Literal["standard", "review"] = "standard" if mode == "standard" else "review"
    return WorkerSessionRequest(
        session_id=session_id,
        task_id="tsk_test_01",
        agent_id=agent_id,
        harness="codex",
        model="gpt-5.6-luna",
        mode=valid_mode,
        clone_dir=clone_dir or str(tmp_path / "clone"),
        log_path=str(tmp_path / "session.jsonl"),
        prompt="Audit commit.",
        mcp_url="http://127.0.0.1:43210/mcp",
        mcp_token="tok_rev_secret_123",
        allowed_mcp_tools=("sourdough_company_state", "sourdough_record_finding"),
        timeout_seconds=30,
    )


def test_build_host_review_argv_forwards_safe_config_and_strips_inherited_mcp(
    tmp_path: pathlib.Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    req = _make_req(tmp_path)
    argv = build_host_review_argv(cfg, req)
    joined = " ".join(argv)
    assert "--ephemeral" in argv
    assert "--ignore-user-config" in argv
    assert "--ignore-rules" in argv
    assert 'model_reasoning_effort="low"' in joined
    assert 'model_reasoning_summary="concise"' in joined
    assert 'model_provider="custom_openai"' in joined
    assert "features.code_mode=false" in joined
    assert "features.code_mode_only=false" in joined
    assert "features.code_mode_host=false" in joined
    assert 'model_providers.custom_openai.base_url="https://api.test"' in joined
    assert 'mcp_servers.sourdough.url="http://127.0.0.1:43210/mcp"' in joined
    assert "erp" not in joined


def test_stage_host_review_auth_matches_api_key_vs_oauth_mode(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_codex = tmp_path / "host_codex"
    fake_codex.mkdir()
    (fake_codex / "auth.json").write_text(
        '{"tokens": {"access_token": "oauth-tok"}}', encoding="utf-8"
    )
    monkeypatch.setenv("CODEX_HOME", str(fake_codex))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy.example/v1")
    monkeypatch.delenv("CODEX_API_KEY", raising=False)

    # API-key mode: forwards OPENAI_API_KEY and does NOT copy personal auth.json.
    home_api = tmp_path / "rev_api"
    home_api.mkdir()
    env_api, secrets_api = stage_host_review_auth(_make_cfg(tmp_path), home_api)
    assert env_api["OPENAI_API_KEY"] == "sk-live-test-key"
    assert env_api["OPENAI_BASE_URL"] == "https://proxy.example/v1"
    assert "sk-live-test-key" in secrets_api
    assert not (home_api / "auth.json").exists()

    # Cleared API-key mode: strips OPENAI_API_KEY and copies 0600 auth.json.
    home_oauth = tmp_path / "rev_oauth"
    home_oauth.mkdir()
    cfg_oauth = _make_cfg(tmp_path, clear_auth_env_vars=("OPENAI_API_KEY",))
    env_oauth, secrets_oauth = stage_host_review_auth(cfg_oauth, home_oauth)
    assert "OPENAI_API_KEY" not in env_oauth
    assert secrets_oauth == []
    staged = home_oauth / "auth.json"
    assert staged.is_file()
    assert (staged.stat().st_mode & 0o777) == 0o600

    # Symlink auth.json must be ignored.
    secret_target = tmp_path / "other_secret.txt"
    secret_target.write_text("do-not-copy", encoding="utf-8")
    (fake_codex / "auth.json").unlink()
    (fake_codex / "auth.json").symlink_to(secret_target)
    home_sym = tmp_path / "rev_sym"
    home_sym.mkdir()
    stage_host_review_auth(cfg_oauth, home_sym)
    assert not (home_sym / "auth.json").exists()


def test_parse_and_log_output_marks_killed_or_timed_out_multiturn_cost_unknown(
    tmp_path: pathlib.Path,
) -> None:
    req = _make_req(tmp_path)
    stdout = json.dumps(
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 800, "cached_input_tokens": 100, "output_tokens": 40},
        }
    )
    scrubber = SecretScrubber(["bridge_secret_xyz"])
    res_ok, obs_ok = parse_and_log_output(
        req,
        rc=0,
        stdout=stdout,
        stderr="",
        scrubber=scrubber,
        extra_secrets=("sk-secret",),
        killed=False,
        timed_out=False,
    )
    assert res_ok.cost_micros is not None
    assert res_ok.cost_micros > 0
    assert res_ok.cost_basis == "harness_reported"
    assert obs_ok is not None
    assert obs_ok[3] == res_ok.cost_micros

    for killed, timed_out in ((True, False), (False, True)):
        res_bad, obs_bad = parse_and_log_output(
            req,
            rc=124 if timed_out else -15,
            stdout=stdout,
            stderr="leak sk-secret bridge_secret_xyz",
            scrubber=scrubber,
            extra_secrets=("sk-secret",),
            killed=killed,
            timed_out=timed_out,
        )
        assert res_bad.input_tokens == 800
        assert res_bad.cost_micros is None
        assert res_bad.cost_basis == "unknown_killed"
        assert obs_bad == (800, 100, 40, None)
        log_text = pathlib.Path(req.log_path).read_text(encoding="utf-8")
        assert "sk-secret" not in log_text
        assert "bridge_secret_xyz" not in log_text


def test_sanitize_untrusted_text_strips_nul_scrubs_and_truncates() -> None:
    scrubber = SecretScrubber(["top-secret-token"])
    raw = "ok\x00top-secret-token " + ("x" * 20_000)
    clean = sanitize_untrusted_text(raw, scrubber)
    assert "\x00" not in clean
    assert "top-secret-token" not in clean
    assert clean.endswith("...[truncated]\n")
    assert len(clean) <= 16_420


def test_harbor_bridge_client_disables_proxy_trust_env() -> None:
    client = HarborBridgeClient(bridge_url="http://127.0.0.1:9999", bridge_token="tok")
    assert client.trust_env is False


@pytest.mark.asyncio
async def test_host_codex_review_worker_uses_readonly_sandbox_and_scrubs_bridge_token(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    company_dir = tmp_path / "company"
    company_dir.mkdir()
    clone_dir = tmp_path / "clone"
    clone_dir.mkdir()
    sandbox = HostOsSandboxProvider(company_dir=company_dir, is_production=False)
    captured: dict[str, object] = {}

    def _fake_prepare(
        *,
        session_id: str,
        work_dir: pathlib.Path,
        command: list[str],
        worker_env: dict[str, str],
        writable: bool,
        extra_rw_paths: tuple[pathlib.Path, ...] = (),
    ) -> tuple[list[str], dict[str, str], None]:
        _ = (session_id, work_dir)
        captured["writable"] = writable
        captured["env"] = dict(worker_env)
        captured["command"] = list(command)
        captured["extra_rw_paths"] = extra_rw_paths
        py = os.path.realpath(sys.executable)
        script = (
            "import json, sys; _ = sys.stdin.read(); "
            "print(json.dumps({'type': 'turn.completed', 'usage': "
            "{'input_tokens': 120, 'cached_input_tokens': 20, 'output_tokens': 10}}))"
        )
        return [py, "-c", script], dict(worker_env), None

    monkeypatch.setattr(sandbox, "prepare_worker_launch", _fake_prepare)
    monkeypatch.setenv("SOURDOUGH_HARBOR_BRIDGE_TOKEN", "bridge-super-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-review-test")

    worker = HostCodexReviewWorker(
        cfg=_make_cfg(tmp_path), sandbox=sandbox, scrubber=SecretScrubber(["bridge-super-secret"])
    )
    req = _make_req(tmp_path, clone_dir=str(clone_dir))
    res = await worker.run_session(req)
    assert res.exit_code == 0
    assert res.input_tokens == 120
    assert res.cost_micros is not None
    assert res.cost_micros > 0
    assert captured["writable"] is False
    env = captured["env"]
    assert isinstance(env, dict)
    assert "SOURDOUGH_HARBOR_BRIDGE_TOKEN" not in env
    assert env["OPENAI_API_KEY"] == "sk-review-test"
    assert env["SOURDOUGH_MCP_TOKEN"] == "tok_rev_secret_123"


@pytest.mark.asyncio
async def test_harbor_bridge_worker_routes_reviewer_agent_to_host_even_in_standard_mode(
    tmp_path: pathlib.Path,
) -> None:
    company_dir = tmp_path / "company"
    company_dir.mkdir()
    db = CompanyDatabase(company_dir)
    try:
        company = CompanyService(
            db=db,
            git_ws=GitWorkspace(company_dir),
            secret_store=LocalAesGcmSecretStore(company_dir),
            scrubber=SecretScrubber([]),
            clock=SystemClock(),
            ids=Uuid7IdGenerator(),
        )
        await company.init_company(name="Route Test", charter_md="# Charter\n", policy={})

        class _NoTouchBridge:
            async def exec_command(
                self,
                *,
                command: str,
                env: Mapping[str, str] | None = None,
                timeout_sec: int | None = None,
            ) -> tuple[int, str, str]:
                _ = (command, env, timeout_sec)
                raise AssertionError("Container bridge must never be called for reviewer agent.")

            async def upload_toml(self, *, config: Mapping[str, object], remote_path: str) -> None:
                _ = (config, remote_path)
                raise AssertionError("Container bridge must never be called for reviewer agent.")

            async def upload_text(self, *, content: str, remote_path: str, filename: str) -> None:
                _ = (content, remote_path, filename)
                raise AssertionError("Container bridge must never be called for reviewer agent.")

        class _NoApproval:
            def has_peer_approval(
                self, task_id: str, author_agent_id: str, checked_sha: str
            ) -> bool:
                _ = (task_id, author_agent_id, checked_sha)
                return False

        seen: list[WorkerSessionRequest] = []

        class _HostRecorder:
            async def run_session(self, request: WorkerSessionRequest) -> WorkerSessionResult:
                seen.append(request)
                return WorkerSessionResult(0, "ok", 10, 0, 5, 100, "harness_reported")

            async def kill_session(self, session_id: str) -> None:
                _ = session_id

        worker = HarborBridgeWorker(
            _make_cfg(tmp_path),
            company,
            _NoApproval(),
            _NoTouchBridge(),
            _HostRecorder(),
            "agt_reviewer",
            SecretScrubber([]),
            "http://127.0.0.1:43210/mcp",
            0.0,
        )
        req = _make_req(tmp_path, mode="standard", agent_id="agt_reviewer")
        res = await worker.run_session(req)
        assert res.exit_code == 0
        assert len(seen) == 1
        assert seen[0].mcp_url == "http://127.0.0.1:43210/mcp"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_harbor_bridge_worker_kill_during_staging_skips_launch_and_timeout_reaps(
    tmp_path: pathlib.Path,
) -> None:
    company_dir = tmp_path / "company"
    company_dir.mkdir()
    db = CompanyDatabase(company_dir)
    try:
        company = CompanyService(
            db=db,
            git_ws=GitWorkspace(company_dir),
            secret_store=LocalAesGcmSecretStore(company_dir),
            scrubber=SecretScrubber([]),
            clock=SystemClock(),
            ids=Uuid7IdGenerator(),
        )
        await company.init_company(name="Kill Test", charter_md="# Charter\n", policy={})
        staging_entered = asyncio.Event()
        staging_release = asyncio.Event()
        commands: list[str] = []

        class _SlowStageBridge:
            def __init__(self, *, mode: str) -> None:
                self.mode = mode

            async def exec_command(
                self,
                *,
                command: str,
                env: Mapping[str, str] | None = None,
                timeout_sec: int | None = None,
            ) -> tuple[int, str, str]:
                _ = (env, timeout_sec)
                commands.append(command)
                if self.mode == "slow_stage" and command.startswith("rm -f"):
                    staging_entered.set()
                    await staging_release.wait()
                    return 0, "", ""
                if self.mode == "timeout_exec" and "codex exec" in command:
                    return 124, "", "timed out"
                return 0, "", ""

            async def upload_toml(self, *, config: Mapping[str, object], remote_path: str) -> None:
                _ = (config, remote_path)

            async def upload_text(self, *, content: str, remote_path: str, filename: str) -> None:
                _ = (content, remote_path, filename)

        class _NoApproval:
            def has_peer_approval(
                self, task_id: str, author_agent_id: str, checked_sha: str
            ) -> bool:
                _ = (task_id, author_agent_id, checked_sha)
                return False

        class _DummyHost:
            async def run_session(self, request: WorkerSessionRequest) -> WorkerSessionResult:
                _ = request
                return WorkerSessionResult(0, "ok")

            async def kill_session(self, session_id: str) -> None:
                _ = session_id

        # 1. Kill during staging must NEVER invoke `codex exec`.
        worker1 = HarborBridgeWorker(
            _make_cfg(tmp_path),
            company,
            _NoApproval(),
            _SlowStageBridge(mode="slow_stage"),
            _DummyHost(),
            "agt_reviewer",
            SecretScrubber([]),
            "http://127.0.0.1:43210/mcp",
            0.0,
        )
        req1 = _make_req(
            tmp_path, session_id="ses_stage_kill", mode="standard", agent_id="agt_builder"
        )
        task1 = asyncio.create_task(worker1.run_session(req1))
        await asyncio.wait_for(staging_entered.wait(), timeout=5.0)
        await worker1.kill_session("ses_stage_kill")
        staging_release.set()
        res1 = await asyncio.wait_for(task1, timeout=5.0)
        assert res1.killed is True
        assert not any("codex exec" in c for c in commands)

        # 2. Timeout (rc == 124) must reap remote pidfile and report cost_micros=None.
        commands.clear()
        worker2 = HarborBridgeWorker(
            _make_cfg(tmp_path),
            company,
            _NoApproval(),
            _SlowStageBridge(mode="timeout_exec"),
            _DummyHost(),
            "agt_reviewer",
            SecretScrubber([]),
            "http://127.0.0.1:43210/mcp",
            0.0,
        )
        req2 = _make_req(
            tmp_path, session_id="ses_timeout_reap", mode="standard", agent_id="agt_builder"
        )
        res2 = await worker2.run_session(req2)
        assert res2.timed_out is True
        assert res2.cost_micros is None
        assert any('kill -"$sig" -"$p"' in c for c in commands)
    finally:
        db.close()
