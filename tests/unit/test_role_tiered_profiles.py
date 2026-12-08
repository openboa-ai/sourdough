"""Domain-neutral tests for role-tiered default profiles & legacy default-only bootstrap."""

from __future__ import annotations

import json
import pathlib
import re

import pytest
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company import BootstrapDeps, BootstrapRequest, load_template_bundle, run_bootstrap
from sourdough.foundation.config import ExecutionProfileConfig, RuntimeConfig
from sourdough.foundation.errors import NotFoundError
from sourdough.runtime.events import SqlEventTransport
from sourdough.server import build_control_plane

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FOUNDING_TEMPLATE = REPO_ROOT / "templates" / "founding"


def test_role_tiered_default_profiles_and_parity_across_founding_client_and_k8s() -> None:
    """Default RuntimeConfig, founding template, FoundingWizard & K8s ConfigMap stay aligned."""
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

    cm_text = (REPO_ROOT / "deploy" / "cloud" / "k8s" / "configmap.yaml").read_text(
        encoding="utf-8"
    )
    m = re.search(r"config\.json:\s*\|\n((?:    .*\n?)+)", cm_text)
    assert m is not None
    embedded = json.loads("\n".join(ln[4:] for ln in m.group(1).splitlines()))
    k8s_cfg = RuntimeConfig.model_validate(embedded)
    assert k8s_cfg.execution_profiles["ceo"].model == "gpt-6.2-sol"
    assert k8s_cfg.execution_profiles["default"].model == "gpt-6.1-terra"


@pytest.mark.asyncio
async def test_legacy_default_only_config_bootstraps_founding_ceo_and_rejects_unknown_profiles(
    tmp_path: pathlib.Path,
) -> None:
    """Legacy default-only configs fall back 'ceo' -> 'default'; unknown refs fail closed."""
    data_dir = tmp_path / "legacy-inst"
    data_dir.mkdir()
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
