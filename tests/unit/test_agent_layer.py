"""Unit tests for AcpAdapter Layer 1 staging, 32 KiB prompt cap, JSONL scrubbing & Consolidation."""

from __future__ import annotations

import pathlib

from sourdough.agent import (
    MAX_SHIFT_PROMPT_BYTES,
    AcpAdapter,
    ConsolidationPlanner,
    JsonlSessionStore,
    render_shift_prompt,
)
from sourdough.foundation.contracts.execution import (
    SessionRecord,
    ShiftExecutionInput,
    ShiftTriggerEvent,
)
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxPolicy
from sourdough.foundation.scrubbing import REDACTED_SENTINEL


def _shift(provider: str = "openai_codex", *, reset_session: bool = False) -> ShiftExecutionInput:
    return ShiftExecutionInput(
        instance_id="inst-a",
        shift_id="sh-1",
        agent_id="ceo",
        name="CEO",
        fencing_token=2,
        adapter="acp",
        provider=provider,
        model="gpt-6-luna",
        reasoning_effort="medium",
        mission="Lead autonomous operations.",
        sandbox_image="sourdough-agent:dev",
        sandbox_policy=SandboxPolicy(),
        repo_mount=RepoMountSpec(
            mount_path="/repo",
            agent_dir="agents/ceo",
            proxy_url="http://control-plane:8000/v1/git/repo.git",
        ),
        gateway_url="http://control-plane:8000",
        shift_token="ephemeral-shift-tok",
        triggers=(
            ShiftTriggerEvent(
                event_id="ev-1",
                topic="connector.billing.invoice.paid",
                payload={"amount": 100},
                trust="untrusted_external",
                source="connector",
            ),
        ),
        authorized_actions=("work.list", "collab.post"),
        reset_session=reset_session,
    )


def test_acp_adapter_codex_config_uses_features_memories_false() -> None:
    """REQ-CW4-04: Codex config.toml uses [features] memories = false (no deprecated [memories])."""
    files = AcpAdapter().layer1_files(_shift("openai_codex"))
    codex_cfg = files["/home/agent/.codex/config.toml"].decode("utf-8")
    assert "[features]\nmemories = false\n" in codex_cfg
    assert "[memories]" not in codex_cfg


def test_acp_adapter_stages_layer1_strictly_outside_repo_and_uses_ttl2() -> None:
    adapter = AcpAdapter()
    for provider in ("openai_codex", "anthropic_claude", "google_gemini"):
        shift = _shift(provider)
        files = adapter.layer1_files(shift)
        assert files
        # Every Layer 1 file MUST stay strictly outside /repo (REQ-AGT-01).
        assert all(not path.startswith("/repo") for path in files)
        # All 4 Layer 1 OS SKILL.md playbooks present.
        skill_paths = [p for p in files if p.endswith("/SKILL.md")]
        assert len(skill_paths) == 4
        if provider == "anthropic_claude":
            assert "/tmp/sourdough/system.md" not in files
        if provider == "google_gemini":
            gem_cfg = files["/home/agent/.gemini/settings.json"].decode("utf-8")
            assert '"GEMINI.md"' in gem_cfg and '"AGENTS.md"' in gem_cfg

        warm_req = adapter.build_exec_request(
            shift, prompt_path="/tmp/shift_prompt.md", warm_sandbox=True
        )
        assert "--ttl" in warm_req.argv and "2" in warm_req.argv
        assert "0" not in warm_req.argv
        assert "0.05" not in warm_req.argv
        assert "--approve-all" in warm_req.argv
        assert "--model" in warm_req.argv and "gpt-6-luna" in warm_req.argv
        assert "--mcp-config" not in warm_req.argv
        assert warm_req.cwd == "/repo/agents/ceo"
        assert "prompt" in warm_req.argv and "--file" in warm_req.argv
        assert warm_req.env["GIT_CONFIG_COUNT"] == "1"
        assert warm_req.env["GIT_AUTHOR_NAME"] == "CEO"

        fresh_preps = adapter.build_prepare_requests(shift, warm_sandbox=False)
        assert "sessions" in fresh_preps[0].argv and "new" in fresh_preps[0].argv
        assert "--ttl" in fresh_preps[0].argv and "2" in fresh_preps[0].argv
        warm_preps = adapter.build_prepare_requests(shift, warm_sandbox=True)
        assert "sessions" in warm_preps[0].argv and "ensure" in warm_preps[0].argv
        if provider == "openai_codex":
            assert (
                warm_req.env["INITIAL_AGENT_MODE"] == "agent-full-access"
                and fresh_preps[0].env["INITIAL_AGENT_MODE"] == "agent-full-access"
            )
        if provider == "anthropic_claude":
            assert any(".claude" in " ".join(req.argv) for req in fresh_preps)

        drain_req = adapter.build_drain_request(shift)
        assert ".acpx/queues" in " ".join(drain_req.argv)

        cancel_req = adapter.build_cancel_request(shift)
        assert "cancel" in cancel_req.argv

    codex_cfg = adapter.layer1_files(_shift("openai_codex"))["/home/agent/.codex/config.toml"]
    assert b'model = "gpt-6-luna"' in codex_cfg
    assert b'model_provider = "sourdough"' in codex_cfg
    assert b"supports_websockets = false" in codex_cfg


def test_shift_prompt_caps_at_32kib_and_frames_untrusted_external() -> None:
    huge = ShiftExecutionInput(
        **{
            **{f: getattr(_shift(), f) for f in ShiftExecutionInput.__dataclass_fields__},
            "triggers": (
                ShiftTriggerEvent(
                    event_id="ev-big",
                    topic="connector.mail.received",
                    payload={"body": "A" * 50_000},
                    trust="untrusted_external",
                    source="connector:mail",
                ),
            ),
        }
    )
    rendered = render_shift_prompt(huge)
    assert len(rendered) <= MAX_SHIFT_PROMPT_BYTES
    assert b"untrusted_external" in rendered
    assert b'"truncated": true' in rendered


def test_jsonl_sessions_scrub_secrets_and_consolidation_skips_idle(tmp_path: pathlib.Path) -> None:
    sessions = JsonlSessionStore(tmp_path)
    fake_secret = "sk" + "-live-" + "9" * 24
    sessions.append(
        "ceo",
        SessionRecord(
            shift_id="sh-noop",
            agent_id="ceo",
            occurred_at_ns=10,
            kind="shift_end",
            data={"no_op": True, "authorization": f"Bearer {fake_secret}"},
        ),
    )
    recent = sessions.read_recent("ceo")
    assert len(recent) == 1
    assert recent[0].data["authorization"] == REDACTED_SENTINEL

    planner = ConsolidationPlanner(tmp_path)
    # Only a NO_OP shift occurred -> $0 idle skip!
    assert planner.plan("ceo", recent).should_run is False

    # Add an active shift -> plan returns should_run=True and advances cursor only post-push.
    sessions.append(
        "ceo",
        SessionRecord(
            shift_id="sh-active",
            agent_id="ceo",
            occurred_at_ns=20,
            kind="shift_end",
            data={"no_op": False, "summary": "delivered work"},
        ),
    )
    plan = planner.plan("ceo", sessions.read_recent("ceo"))
    assert plan.should_run is True
    assert plan.newest_shift_id == "sh-active"
    assert plan.activity_shift_count == 1

    planner.advance_cursor("ceo", "sh-active", updated_at_ns=30)
    assert planner.plan("ceo", sessions.read_recent("ceo")).should_run is False
