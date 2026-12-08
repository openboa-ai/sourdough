"""Wave 3 tests for REQ-W3-01..03 (role-tiered profiles, compose overlay & quant bundle)."""

from __future__ import annotations

import ast
import base64
import importlib.util
import json
import pathlib
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
import uvicorn
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company import BootstrapDeps, BootstrapRequest, load_template_bundle, run_bootstrap
from sourdough.foundation.config import ExecutionProfileConfig, RuntimeConfig
from sourdough.foundation.contracts.repos import PublishRequest
from sourdough.foundation.errors import NotFoundError, PolicyDeniedError
from sourdough.runtime.events import SqlEventTransport
from sourdough.server import ControlPlaneRuntime, build_control_plane

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
QUANT_TEMPLATE = REPO_ROOT / "templates" / "quant-hillclimb"
FOUNDING_TEMPLATE = REPO_ROOT / "templates" / "founding"
BOOTSTRAP_SCRIPT = REPO_ROOT / "deploy" / "scripts" / "bootstrap_quant_stack.py"
DOUGHNUT_OVERLAY = REPO_ROOT / "deploy" / "docker-compose.doughnut.yml"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _assert_role_connector_grants(rt: ControlPlaneRuntime) -> None:
    sbox = {"env": "sandbox"}
    live = {"env": "live"}
    pol = rt.policies
    assert pol.authorize(
        actor_id="agent:quant-researcher",
        action="connector.nautilus_trader.submit_batch_backtest",
        context=sbox,
    ).allowed
    assert pol.authorize(
        actor_id="agent:quant-researcher",
        action="connector.nautilus_trader.deploy_paper",
        context=sbox,
    ).allowed
    assert not pol.authorize(
        actor_id="agent:quant-researcher",
        action="connector.nautilus_trader.promote_champion",
        context=sbox,
    ).allowed
    assert not pol.authorize(
        actor_id="agent:quant-researcher",
        action="connector.nautilus_trader.submit_batch_backtest",
        context=live,
    ).allowed
    assert not pol.authorize(actor_id="agent:quant-researcher", action="ledger.post").allowed
    assert pol.authorize(
        actor_id="agent:risk-reviewer",
        action="connector.nautilus_trader.get_diagnostics",
        context=sbox,
    ).allowed
    assert not pol.authorize(
        actor_id="agent:risk-reviewer",
        action="connector.nautilus_trader.deploy_paper",
        context=sbox,
    ).allowed
    assert pol.authorize(
        actor_id="agent:ceo",
        action="connector.nautilus_trader.promote_champion",
        context=sbox,
    ).allowed
    assert not pol.authorize(
        actor_id="agent:ceo",
        action="connector.nautilus_trader.promote_champion",
        context=live,
    ).allowed
    assert not pol.authorize(actor_id="agent:ceo", action="ledger.post").allowed
    assert not pol.authorize(
        actor_id="agent:finance",
        action="connector.nautilus_trader.submit_batch_backtest",
        context=sbox,
    ).allowed
    assert not pol.authorize(
        actor_id="agent:finance",
        action="connector.nautilus_trader.get_diagnostics",
        context=sbox,
    ).allowed


def test_role_tiered_default_profiles_and_parity_across_templates_client_and_k8s() -> None:
    """REQ-W3-01: Default config, founding templates, FoundingWizard & K8s ConfigMap align."""
    cfg = RuntimeConfig()
    assert set(cfg.execution_profiles.keys()) == {"default", "ceo"}
    assert cfg.execution_profiles["ceo"].model == "gpt-6.2-sol"
    assert cfg.execution_profiles["default"].model == "gpt-6.1-terra"
    assert ExecutionProfileConfig().model == "gpt-6.1-terra"
    assert (
        cfg.execution_profiles["ceo"].adapter == cfg.execution_profiles["default"].adapter == "acp"
    )
    assert (
        cfg.execution_profiles["ceo"].provider
        == cfg.execution_profiles["default"].provider
        == "openai_codex"
    )

    founding_team = json.loads((FOUNDING_TEMPLATE / "team.yaml").read_text(encoding="utf-8"))
    by_id_founding = {a["agent_id"]: a["execution_profile_ref"] for a in founding_team["agents"]}
    assert by_id_founding == {"ceo": "ceo", "finance": "default"}

    wizard_src = (
        REPO_ROOT / "apps" / "client" / "src" / "components" / "FoundingWizard.tsx"
    ).read_text(encoding="utf-8")
    assert 'agent_id: "ceo"' in wizard_src
    assert 'execution_profile_ref: "ceo"' in wizard_src
    assert 'execution_profile_ref: "default"' in wizard_src

    quant_team = json.loads((QUANT_TEMPLATE / "team.yaml").read_text(encoding="utf-8"))
    by_id_quant = {a["agent_id"]: a["execution_profile_ref"] for a in quant_team["agents"]}
    assert by_id_quant == {
        "ceo": "ceo",
        "quant-researcher": "default",
        "risk-reviewer": "default",
        "finance": "default",
    }

    cm_text = (REPO_ROOT / "deploy" / "cloud" / "k8s" / "configmap.yaml").read_text(
        encoding="utf-8"
    )
    m = re.search(r"config\.json:\s*\|\n((?:    .*\n?)+)", cm_text)
    assert m is not None
    embedded = json.loads("\n".join(ln[4:] for ln in m.group(1).splitlines()))
    k8s_cfg = RuntimeConfig.model_validate(embedded)
    assert k8s_cfg.execution_profiles["ceo"].model == "gpt-6.2-sol"
    assert k8s_cfg.execution_profiles["default"].model == "gpt-6.1-terra"


def test_doughnut_compose_overlay_isolation_and_stdlib_bootstrap_script_boundary() -> None:
    """REQ-W3-02: Compose overlay stays egress-only/paper-only; bootstrap script imports 0 src/."""
    assert DOUGHNUT_OVERLAY.is_file()
    yml = DOUGHNUT_OVERLAY.read_text(encoding="utf-8")
    assert "\t" not in yml
    assert "DOUGHNUT_EXECUTION_MODE: paper" in yml
    assert "DOUGHNUT_MARKET_FEED:" in yml
    assert "read_only: true" in yml
    assert "no-new-privileges:true" in yml
    assert "- ALL" in yml
    assert "sourdough_egress" in yml
    assert "sourdough_sandbox_internal" not in yml.split("services:", 1)[1]
    assert "sourdough_docker_ctl" not in yml
    assert ":8000" not in yml

    tree = ast.parse(BOOTSTRAP_SCRIPT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("sourdough")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("sourdough")


def _push_work_branch(
    bare_repo: pathlib.Path,
    wt: pathlib.Path,
    branch: str,
    rel_path: str,
    content: str,
) -> None:
    git_env = {
        "GIT_TERMINAL_PROMPT": "0",
        "SOURDOUGH_BYPASS_HOOK": "1",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    }
    if not wt.exists():
        subprocess.run(
            ["git", "clone", str(bare_repo), str(wt)], check=True, capture_output=True, timeout=30
        )
    subprocess.run(
        ["git", "checkout", "-B", branch, "origin/main"],
        cwd=wt,
        check=True,
        capture_output=True,
        timeout=30,
    )
    target = wt / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=wt, check=True, capture_output=True, timeout=30)
    subprocess.run(
        ["git", "-c", "user.name=quant", "-c", "user.email=qr@local", "commit", "-m", branch],
        cwd=wt,
        check=True,
        capture_output=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "push", "origin", branch],
        cwd=wt,
        check=True,
        capture_output=True,
        timeout=30,
        env=git_env,
    )


@pytest.mark.asyncio
async def test_quant_hillclimb_template_bundle_bootstrap_protected_paths_and_widget_manifest(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-W3-03: quant-hillclimb bundle bootstraps, protects company/live/** & defines widgets."""
    spec, files = load_template_bundle(QUANT_TEMPLATE)
    widget = json.loads(files["company/widgets/hillclimb-brief.json"].decode("utf-8"))
    assert widget["version"] == 1
    assert 5 <= widget["refresh_seconds"] <= 3600
    view_ids = {
        b["source"]["view_id"] for b in widget["blocks"] if b["source"]["kind"] == "connector_view"
    }
    assert view_ids == {
        "arena_kpis",
        "equity_curves",
        "strategy_leaderboard",
        "live_positions_fills",
        "hillclimb_lineage",
    }
    assert any(
        b["source"]["kind"] == "repo_file"
        and b["source"]["path"] == "company/widgets/hillclimb-notes.md"
        for b in widget["blocks"]
    )
    # 12-column WidgetGridRenderer spans: metrics=4, series=8, wide tables/markdown=12.
    assert {b["id"]: b["span"] for b in widget["blocks"]} == {
        "arena-kpis": 4,
        "equity-curves": 8,
        "research-brief": 12,
        "leaderboard": 12,
        "positions-fills": 12,
        "lineage": 12,
    }

    data_dir = tmp_path / "inst"
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        deps = BootstrapDeps(
            state=rt.state,
            repo=rt.repo,
            policies=rt.policies,
            agents=rt.agents,
            work_board=rt.work_board,
            timers=rt.timer_scheduler,
            audit=rt.audit,
        )
        res1 = await run_bootstrap(
            deps, BootstrapRequest(template_spec=spec, repo_files=files, actor_id="board:owner")
        )
        assert res1["agents_created"] == 4
        assert res1["agents"] == ["ceo", "quant-researcher", "risk-reviewer", "finance"]
        assert rt.agents.get("ceo").execution_profile_ref == "ceo"
        assert rt.agents.get("quant-researcher").execution_profile_ref == "default"
        assert rt.agents.get("risk-reviewer").execution_profile_ref == "default"
        assert rt.agents.get("finance").execution_profile_ref == "default"

        res2 = await run_bootstrap(
            deps, BootstrapRequest(template_spec=spec, repo_files=files, actor_id="board:owner")
        )
        assert res2["agents_created"] == 0

        # Protected paths: block peer merge to company/live/**, allow peer merge to strategies/**.
        bare = data_dir / "repo.git"
        wt = tmp_path / "wt"
        _push_work_branch(
            bare, wt, "work/quant-researcher/live-attempt", "company/live/live.json", '{"live":1}\n'
        )
        with pytest.raises(PolicyDeniedError, match="Board-only"):
            rt.repo.publish_change(
                PublishRequest(
                    branch="work/quant-researcher/live-attempt",
                    mode="merge",
                    actor_id="agent:risk-reviewer",
                    is_board_actor=False,
                )
            )

        _push_work_branch(
            bare, wt, "work/quant-researcher/strat-v1", "company/strategies/ema-v1.md", "# EMA v1\n"
        )
        merged = rt.repo.publish_change(
            PublishRequest(
                branch="work/quant-researcher/strat-v1",
                mode="merge",
                actor_id="agent:risk-reviewer",
                is_board_actor=False,
            )
        )
        assert merged.commit_sha
    finally:
        rt.state.close()
        if isinstance(rt.events, SqlEventTransport):
            rt.events.close()


def _start_stub_arena() -> tuple[HTTPServer, int]:
    class _ArenaHealthStub(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok","execution_mode":"paper"}')

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    port = _free_port()
    srv = HTTPServer(("127.0.0.1", port), _ArenaHealthStub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


def _build_file_secret_control_plane(
    tmp_path: pathlib.Path, admin_port: int
) -> tuple[ControlPlaneRuntime, uvicorn.Server, threading.Thread]:
    data_dir = tmp_path / "sd-data"
    secrets_dir = tmp_path / "secrets"
    data_dir.mkdir()
    secrets_dir.mkdir()

    rt_init = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    snap = rt_init.config_manager.get()
    rt_init.config_manager.patch(
        {
            "secrets": {"backend": "file", "secrets_dir": str(secrets_dir)},
            "admin_ingress": {"bind_host": "127.0.0.1", "bind_port": admin_port},
        },
        base_hash=snap.base_hash,
    )
    rt_init.state.close()
    if isinstance(rt_init.events, SqlEventTransport):
        rt_init.events.close()

    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    uv_cfg = uvicorn.Config(
        rt.server.admin_app, host="127.0.0.1", port=admin_port, log_level="error"
    )
    uv_srv = uvicorn.Server(uv_cfg)
    uv_thread = threading.Thread(target=uv_srv.run, daemon=True)
    uv_thread.start()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not uv_srv.started:
        time.sleep(0.05)
    return rt, uv_srv, uv_thread


def _seed_test_env_connector(mod: Any, admin_url: str, arena_url: str) -> Any:
    """Pre-register nautilus_trader in 'test' env to verify bootstrap normalizes to 'sandbox'."""
    api = mod.AdminHttpClient(admin_url)
    presets = api.require("GET", "/v1/admin/connectors/catalog").get("presets", ())
    preset = next(p for p in presets if p.get("preset_id") == "nautilus_trader")
    api.require(
        "POST",
        "/v1/admin/connectors",
        {
            "name": "nautilus_trader",
            "preset_id": "nautilus_trader",
            "adapter_type": preset["adapter_type"],
            "environment": "test",
            "auth_kind": "none",
            "inbound_mode": "webhook",
            "config": {**preset["default_config"], "base_url": arena_url},
            "call_policy": {**preset["default_call_policy"], "allowed_hosts": ["127.0.0.1"]},
        },
        ok_codes=(200, 201),
    )
    return api


def test_bootstrap_quant_stack_script_idempotent_and_enforces_least_privilege_grants(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-W3-02: bootstrap_quant_stack.py runs idempotently and binds least-privilege grants."""
    arena_srv, arena_port = _start_stub_arena()
    admin_port = _free_port()
    rt, uv_srv, uv_thread = _build_file_secret_control_plane(tmp_path, admin_port)

    try:
        mod_spec = importlib.util.spec_from_file_location("bootstrap_quant_stack", BOOTSTRAP_SCRIPT)
        assert mod_spec is not None and mod_spec.loader is not None
        mod = importlib.util.module_from_spec(mod_spec)
        sys.modules["bootstrap_quant_stack"] = mod
        mod_spec.loader.exec_module(mod)

        admin_url = f"http://127.0.0.1:{admin_port}"
        arena_url = f"http://127.0.0.1:{arena_port}"
        wh_secret = "whsec_" + base64.b64encode(b"wave3-unit-test-webhook").decode("ascii")

        # Missing shared webhook secret MUST fail closed.
        with pytest.raises(ValueError, match="Missing shared webhook secret"):
            mod.bootstrap_quant_stack(
                mod.BootstrapStackConfig(
                    admin_url=admin_url,
                    doughnut_internal_url=arena_url,
                    doughnut_health_url=f"{arena_url}/healthz",
                    template_dir=QUANT_TEMPLATE,
                    webhook_secret="",
                )
            )
        with pytest.raises(SystemExit) as exc_cli:
            mod.main(["--admin-url", admin_url, "--webhook-secret", ""])
        assert exc_cli.value.code == 2

        pre_api = _seed_test_env_connector(mod, admin_url, arena_url)
        boot_cfg = mod.BootstrapStackConfig(
            admin_url=admin_url,
            doughnut_internal_url=arena_url,
            doughnut_health_url=f"{arena_url}/healthz",
            template_dir=QUANT_TEMPLATE,
            ceo_model="gpt-6.2-sol",
            default_model="gpt-6.1-terra",
            reasoning_effort="low",
            shift_timeout_seconds=180,
            max_parallel_agents=4,
            webhook_secret=wh_secret,
        )
        res1 = mod.bootstrap_quant_stack(boot_cfg)
        assert res1["ok"] is True and res1["connector_health"]["ok"] is True
        assert res1["profiles"]["ceo"] == "gpt-6.2-sol"
        assert res1["profiles"]["default"] == "gpt-6.1-terra"
        conns = pre_api.require("GET", "/v1/admin/connectors").get("connectors", ())
        assert next(c for c in conns if c["name"] == "nautilus_trader")["environment"] == "sandbox"

        res2 = mod.bootstrap_quant_stack(boot_cfg)
        assert res2["ok"] is True and res2["bootstrap"]["agents_created"] == 0
        _assert_role_connector_grants(rt)
    finally:
        uv_srv.should_exit = True
        uv_thread.join(timeout=5.0)
        arena_srv.shutdown()
        arena_srv.server_close()
        rt.state.close()
        if isinstance(rt.events, SqlEventTransport):
            rt.events.close()


@pytest.mark.asyncio
async def test_legacy_default_only_config_bootstraps_founding_ceo_and_rejects_unknown_profiles(
    tmp_path: pathlib.Path,
) -> None:
    """REQ-W3-01: Legacy default-only configs fall back 'ceo' -> 'default'; others fail closed."""
    data_dir = tmp_path / "legacy-inst"
    data_dir.mkdir()
    # Persist a pre-Wave-3 config.json defining ONLY execution_profiles.default.
    (data_dir / "config.json").write_text(
        json.dumps(
            {
                "execution_profiles": {
                    "default": {
                        "adapter": "acp",
                        "provider": "openai_codex",
                        "model": "gpt-6.1-terra",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    rt = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        assert set(rt.config_manager.get().config.execution_profiles.keys()) == {"default"}
        deps = BootstrapDeps(
            state=rt.state,
            repo=rt.repo,
            policies=rt.policies,
            agents=rt.agents,
            work_board=rt.work_board,
            timers=rt.timer_scheduler,
            audit=rt.audit,
        )
        spec, files = load_template_bundle(FOUNDING_TEMPLATE)
        res = await run_bootstrap(
            deps, BootstrapRequest(template_spec=spec, repo_files=files, actor_id="board:owner")
        )
        assert res["agents_created"] == 2
        assert rt.agents.get("ceo").execution_profile_ref == "default"
        assert rt.agents.get("finance").execution_profile_ref == "default"

        # Unknown custom profile reference MUST still fail closed!
        bad_spec = {
            **spec,
            "agents": [
                {
                    "agent_id": "bad-agent",
                    "role": "Analyst",
                    "execution_profile_ref": "nonexistent-profile",
                    "mission": "Should fail closed.",
                    "grant_policies": [],
                    "boundary_policies": [],
                }
            ],
        }
        with pytest.raises(NotFoundError, match="nonexistent-profile"):
            await run_bootstrap(
                deps,
                BootstrapRequest(template_spec=bad_spec, repo_files={}, actor_id="board:owner"),
            )
    finally:
        rt.state.close()
        if isinstance(rt.events, SqlEventTransport):
            rt.events.close()
