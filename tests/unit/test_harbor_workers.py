"""Offline `$0` unit tests for `scripts/harbor_workers.py` and platform host review overrides."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
import time
from typing import TYPE_CHECKING, Literal

import pytest
from scripts.harbor_workers import (
    HarborBridgeClient,
    HarborBridgeWorker,
    HarborRunnerConfig,
    build_host_codex_overrides,
    build_host_review_worker,
    compose_session_prompt,
    load_review_findings,
    parse_and_log_output,
    sanitize_untrusted_text,
)

from sourdough.company.company import CompanyService
from sourdough.domain.clock import SystemClock
from sourdough.domain.errors import ValidationError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.domain.types import WorkerSessionRequest, WorkerSessionResult
from sourdough.platform.containment import HostOsSandboxProvider
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.harness_cli import (
    build_harness_argv,
    collect_host_codex_auth_env,
    validate_codex_config_overrides,
)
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


def test_build_host_codex_overrides_and_platform_argv_strip_inherited_mcp(
    tmp_path: pathlib.Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    req = _make_req(tmp_path)
    overrides = build_host_codex_overrides(cfg)
    extra_env: dict[str, str] = {}
    temp_dirs: list[pathlib.Path] = []
    argv = build_harness_argv(
        req,
        for_oci=False,
        temp_files=[],
        extra_env_out=extra_env,
        temp_dirs=temp_dirs,
        codex_config_overrides=overrides,
    )
    joined = " ".join(argv)
    assert "--ephemeral" in argv
    assert "--ignore-user-config" in argv
    assert "--ignore-rules" in argv
    assert 'model_reasoning_effort="low"' in joined
    assert 'model_reasoning_summary="concise"' in joined
    assert 'model_provider="custom_openai"' in joined
    assert "features.shell_tool=false" in joined
    assert "features.unified_exec=false" in joined
    assert "features.hooks=false" in joined
    assert "features.code_mode=false" in joined
    assert "features.code_mode_only=false" in joined
    assert "features.code_mode_host=false" in joined
    assert 'model_providers.custom_openai.base_url="https://api.test"' in joined
    assert 'mcp_servers.sourdough.url="http://127.0.0.1:43210/mcp"' in joined
    assert "erp" not in joined

    for bad_key in ("mcp_servers.evil.url", "hooks.pre_run", "sandbox_mode"):
        with pytest.raises(ValidationError):
            validate_codex_config_overrides(((bad_key, '"x"'),))


def test_collect_host_codex_auth_env_respects_clear_auth_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy.example/v1")
    monkeypatch.delenv("CODEX_API_KEY", raising=False)

    env_api, secrets_api = collect_host_codex_auth_env()
    assert env_api["OPENAI_API_KEY"] == "sk-live-test-key"
    assert env_api["OPENAI_BASE_URL"] == "https://proxy.example/v1"
    assert "sk-live-test-key" in secrets_api

    env_cleared, secrets_cleared = collect_host_codex_auth_env(
        clear_auth_env_vars=("OPENAI_API_KEY",)
    )
    assert "OPENAI_API_KEY" not in env_cleared
    assert secrets_cleared == []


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
async def test_platform_host_review_worker_readonly_auth_scrub_and_reaps_descendants(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    company_dir = tmp_path / "company"
    company_dir.mkdir()
    clone_dir = tmp_path / "clone"
    clone_dir.mkdir()
    fake_codex = tmp_path / "host_codex"
    fake_codex.mkdir()
    (fake_codex / "auth.json").write_text('{"tokens": {"access_token": "oauth"}}', encoding="utf-8")
    pid_file = tmp_path / "bg_child.pid"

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
        captured["env"] = dict(worker_env)
        captured["command"] = list(command)
        captured["has_auth_file"] = (pathlib.Path(worker_env["CODEX_HOME"]) / "auth.json").exists()
        py = os.path.realpath(sys.executable)
        script = (
            "import json, pathlib, subprocess, sys; _ = sys.stdin.read(); "
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(c.pid)); "
            "print('leak sk-review-test bridge-super-secret'); "
            "print(json.dumps({'type': 'turn.completed', 'usage': "
            "{'input_tokens': 120, 'cached_input_tokens': 20, 'output_tokens': 10}}))"
        )
        return [py, "-c", script], dict(worker_env), None

    monkeypatch.setattr(sandbox, "prepare_worker_launch", _fake_prepare)
    monkeypatch.setenv("CODEX_HOME", str(fake_codex))
    monkeypatch.setenv("SOURDOUGH_HARBOR_BRIDGE_TOKEN", "bridge-super-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-review-test")

    worker = build_host_review_worker(
        cfg=_make_cfg(tmp_path), sandbox=sandbox, scrubber=SecretScrubber(["bridge-super-secret"])
    )
    # Even if forced into standard mode, force_read_only=True MUST keep writable=False.
    req = _make_req(tmp_path, mode="standard", clone_dir=str(clone_dir))
    res = await worker.run_session(req)
    assert res.exit_code == 0
    assert res.input_tokens == 120
    assert res.cost_micros is not None
    assert res.cost_micros > 0
    assert captured["writable"] is False
    assert captured["has_auth_file"] is False
    env = captured["env"]
    assert isinstance(env, dict)
    assert "SOURDOUGH_HARBOR_BRIDGE_TOKEN" not in env
    assert env["OPENAI_API_KEY"] == "sk-review-test"
    assert env["SOURDOUGH_MCP_TOKEN"] == "tok_rev_secret_123"
    log_text = pathlib.Path(req.log_path).read_text(encoding="utf-8")
    assert "sk-review-test" not in log_text
    assert "bridge-super-secret" not in log_text
    # Background child spawned by host review MUST be reaped on normal completion.
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    await asyncio.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


@pytest.mark.asyncio
async def test_load_review_findings_preserves_newest_and_truncation_notice(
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
        await company.init_company(name="Findings Test", charter_md="# Charter\n", policy={})
        agent = company.create_agent(
            slug="reviewer",
            name="Reviewer",
            harness="codex",
            model="gpt-5.6-luna",
            role_summary="Reviewer",
            writable_path_globs=(),
            daily_budget_micros=500_000_000,
        )
        with db.write_tx() as tx:
            tx.execute(
                "INSERT INTO tasks (task_id, agent_id, mode, status, priority, depth, title, "
                "instructions, created_at, updated_at) VALUES "
                "('tsk_parent', ?, 'standard', 'running', 1, 0, 'Parent', 'x', "
                "'2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')",
                (agent["agent_id"],),
            )
            tx.execute(
                "INSERT INTO tasks (task_id, parent_task_id, agent_id, mode, status, priority, "
                "depth, title, instructions, created_at, updated_at) VALUES "
                "('tsk_rev', 'tsk_parent', ?, 'review', 'done', 1, 1, 'Rev', 'x', "
                "'2026-01-01T00:00:01.000000Z', '2026-01-01T00:00:01.000000Z')",
                (agent["agent_id"],),
            )
            for idx in range(21):
                ts = f"2026-01-01T00:01:{idx:02d}.000000Z"
                tx.execute(
                    "INSERT INTO findings (finding_id, task_id, agent_id, severity, title, "
                    "summary, evidence_json, status, created_at, updated_at) VALUES "
                    "(?, 'tsk_rev', ?, 'critical', ?, ?, '{}', 'open', ?, ?)",
                    (
                        f"fnd_{idx:04d}",
                        agent["agent_id"],
                        f"Defect #{idx}",
                        f"Detail {idx}",
                        ts,
                        ts,
                    ),
                )

        rows, truncated = load_review_findings(company, "tsk_parent")
        assert truncated is True
        assert len(rows) == 20
        titles = [str(r["title"]) for r in rows]
        assert "Defect #20" in titles
        assert "Defect #0" not in titles
        prompt = compose_session_prompt(
            cfg=_make_cfg(tmp_path),
            request=_make_req(tmp_path, mode="standard", agent_id="agt_builder"),
            company=company,
            review_findings=rows,
            findings_truncated=truncated,
        )
        assert "[Truncated:" in prompt
        assert "Defect #20" in prompt
    finally:
        db.close()


@pytest.mark.asyncio
async def test_harbor_bridge_worker_enforces_merge_gate_provenance_for_host_reviews(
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
                raise AssertionError("Container bridge must never be called for reviewer/review.")

            async def upload_toml(self, *, config: Mapping[str, object], remote_path: str) -> None:
                _ = (config, remote_path)
                raise AssertionError("Container bridge must never be called for reviewer/review.")

            async def upload_text(self, *, content: str, remote_path: str, filename: str) -> None:
                _ = (content, remote_path, filename)
                raise AssertionError("Container bridge must never be called for reviewer/review.")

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
            time.monotonic(),
        )
        # 1. Worker-selected reviewer in standard mode MUST fail closed (exit 126).
        res_std = await worker.run_session(
            _make_req(tmp_path, mode="standard", agent_id="agt_reviewer")
        )
        assert res_std.exit_code == 126
        assert seen == []

        # 2. Worker-spawned review task WITHOUT MergeGate audit provenance MUST fail closed.
        res_untrusted_rev = await worker.run_session(
            _make_req(tmp_path, mode="review", agent_id="agt_reviewer")
        )
        assert res_untrusted_rev.exit_code == 126
        assert seen == []

        # 3. Trusted MergeGate-spawned review task routes cleanly to host with inlined evidence.
        clone = tmp_path / "clone"
        clone.mkdir()
        (clone / "deliverable.md").write_text(
            "Builder draft.\n" + ("y" * 200_000), encoding="utf-8"
        )
        (clone / "container_snapshot.txt").write_text("=== PWD ===\n/app\n", encoding="utf-8")
        with db.write_tx() as tx:
            company.record_audit(
                tx,
                actor_type="system",
                actor_id="merge_gate",
                event_type="task.review_spawned",
                resource_type="task",
                resource_id="tsk_test_01",
                detail={"parent_task_id": "tsk_root", "checked_sha": "a" * 40},
            )
        req_ok = _make_req(tmp_path, mode="review", agent_id="agt_reviewer", clone_dir=str(clone))
        res_ok = await worker.run_session(req_ok)
        assert res_ok.exit_code == 0
        assert len(seen) == 1
        assert seen[0].mcp_url == "http://127.0.0.1:43210/mcp"
        assert "<untrusted_deliverable>" in seen[0].prompt
        assert "Builder draft." in seen[0].prompt
        assert "...[truncated]" in seen[0].prompt
        assert len(seen[0].prompt) < 40_000
        assert "<untrusted_container_snapshot>" in seen[0].prompt

        # 4. Exhausted wall-clock budget must return timed_out without launching any worker.
        expired_worker = HarborBridgeWorker(
            _make_cfg(tmp_path, max_wall_seconds=30),
            company,
            _NoApproval(),
            _NoTouchBridge(),
            _HostRecorder(),
            "agt_reviewer",
            SecretScrubber([]),
            "http://127.0.0.1:43210/mcp",
            time.monotonic() - 31.0,
        )
        res_exp = await expired_worker.run_session(req_ok)
        assert res_exp.timed_out is True
        assert res_exp.exit_code == 124
        assert res_exp.cost_micros is None
        assert len(seen) == 1
    finally:
        db.close()


class _FakeBridgeForReap:
    def __init__(
        self,
        *,
        mode: str,
        commands: list[str],
        staging_entered: asyncio.Event,
        staging_release: asyncio.Event,
    ) -> None:
        self.mode = mode
        self._commands = commands
        self._entered = staging_entered
        self._release = staging_release

    async def exec_command(
        self,
        *,
        command: str,
        env: Mapping[str, str] | None = None,
        timeout_sec: int | None = None,
    ) -> tuple[int, str, str]:
        _ = (env, timeout_sec)
        self._commands.append(command)
        if self.mode == "slow_stage" and command.startswith("rm -f"):
            self._entered.set()
            await self._release.wait()
            return 0, "", ""
        if self.mode == "timeout_exec" and "codex exec" in command:
            return 124, "", "timed out"
        if self.mode == "transport_drop" and "codex exec" in command:
            return 1, "", "Bridge /exec transport error: connection closed"
        return 0, "", ""

    async def upload_toml(self, *, config: Mapping[str, object], remote_path: str) -> None:
        _ = (config, remote_path)

    async def upload_text(self, *, content: str, remote_path: str, filename: str) -> None:
        _ = (content, remote_path, filename)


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

        worker1 = HarborBridgeWorker(
            _make_cfg(tmp_path),
            company,
            _NoApproval(),
            _FakeBridgeForReap(
                mode="slow_stage",
                commands=commands,
                staging_entered=staging_entered,
                staging_release=staging_release,
            ),
            _DummyHost(),
            "agt_reviewer",
            SecretScrubber([]),
            "http://127.0.0.1:43210/mcp",
            time.monotonic(),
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

        for mode_name, exp_rc, exp_to in (
            ("timeout_exec", 124, True),
            ("transport_drop", 1, False),
        ):
            commands.clear()
            w_fail = HarborBridgeWorker(
                _make_cfg(tmp_path),
                company,
                _NoApproval(),
                _FakeBridgeForReap(
                    mode=mode_name,
                    commands=commands,
                    staging_entered=staging_entered,
                    staging_release=staging_release,
                ),
                _DummyHost(),
                "agt_reviewer",
                SecretScrubber([]),
                "http://127.0.0.1:43210/mcp",
                time.monotonic(),
            )
            req_fail = _make_req(
                tmp_path, session_id=f"ses_{mode_name}", mode="standard", agent_id="agt_builder"
            )
            res_fail = await w_fail.run_session(req_fail)
            assert res_fail.exit_code == exp_rc
            assert res_fail.timed_out is exp_to
            assert res_fail.cost_micros is None
            assert any('kill -"$sig" -"$p"' in c and 'kill -0 -"$p"' in c for c in commands)
            assert any('kill -"$sig" -"$child"' in c and "codex exec" in c for c in commands)
    finally:
        db.close()
