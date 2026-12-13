"""Deterministic `$0` Loop-1 black-box evaluation runner (`python -m evals.run_evals`)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import re
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import httpx

from evals.client import BlackBoxNodeHarness
from evals.live_evals import (
    DEFAULT_LIVE_MODEL,
    run_live_cli,
)
from evals.llm_fixture import (
    LoopbackLlmFixture,
    RecordedLlmCall,
    ScriptedReply,
    ScriptedToolCall,
)

_SESSION_ID_RE = re.compile(r"ses_[0-9a-f-]+")


@dataclass(frozen=True, slots=True)
class EvalResult:
    """Structured outcome for one deterministic black-box scenario."""

    scenario_id: str
    passed: bool
    duration_ms: int
    assertions_passed: int
    detail: str


type ScenarioFn = Callable[[], tuple[int, str]]


def _run_with_fixture(
    handler: Callable[[RecordedLlmCall, int], ScriptedReply],
    body: Callable[[BlackBoxNodeHarness, LoopbackLlmFixture], tuple[int, str]],
) -> tuple[int, str]:
    fixture = LoopbackLlmFixture(handler=handler)
    fixture.start()
    harness = BlackBoxNodeHarness(llm_base_url=fixture.base_url)
    try:
        harness.start()
        return body(harness, fixture)
    finally:
        harness.stop()
        fixture.stop()


def _extract_child_session_id(call: RecordedLlmCall) -> str | None:
    for msg in reversed(call.messages):
        if "child_session_id" in msg["content"]:
            m = _SESSION_ID_RE.search(msg["content"])
            if m is not None:
                return m.group(0)
    return None


def _scenario_autonomous_delivery() -> tuple[int, str]:
    def _llm(_call: RecordedLlmCall, turn: int) -> ScriptedReply:
        if turn == 0:
            return ScriptedReply(
                text="Writing Q2 reliability digest.",
                tool_calls=(
                    ScriptedToolCall(
                        call_id="tc_write_1",
                        name="workspace_write",
                        arguments={
                            "path": "workspace/reports/q2-digest.md",
                            "content": "# Q2 Reliability Digest\n\nAll SLOs green.\n",
                        },
                    ),
                ),
            )
        return ScriptedReply(
            text="Completing task.",
            tool_calls=(
                ScriptedToolCall(
                    call_id="tc_done_1",
                    name="task_complete",
                    arguments={"summary": "Shipped Q2 reliability digest."},
                ),
            ),
        )

    def _run(harness: BlackBoxNodeHarness, _fixture: LoopbackLlmFixture) -> tuple[int, str]:
        comp_id, agent_id = harness.create_company_and_agent(slug="eval-delivery")
        r_task = harness.request(
            "POST",
            f"/api/v1/companies/{comp_id}/tasks",
            scope=comp_id,
            json_body={
                "title": "Ship Q2 reliability digest",
                "description": "Write workspace/reports/q2-digest.md and complete cleanly.",
                "owner_agent_id": agent_id,
            },
        )
        assert r_task.status_code == 201, f"create task failed: {r_task.text}"
        task_id = str(r_task.json()["task_id"])

        done = harness.wait_for_task_status(comp_id, task_id, {"done"})
        assert done.get("rollback_ref") is not None, f"missing rollback_ref: {done}"

        r_file = harness.request(
            "GET",
            f"/api/v1/companies/{comp_id}/workspace/file?path=workspace/reports/q2-digest.md",
            scope=comp_id,
        )
        assert r_file.status_code == 200, f"merged file missing: {r_file.text}"
        assert "All SLOs green." in r_file.json()["content"]

        r_brief = harness.request("GET", f"/api/v1/companies/{comp_id}/briefing", scope=comp_id)
        assert r_brief.status_code == 200, r_brief.text
        brief = r_brief.json()
        assert brief["presence"] == "quiet", f"unexpected presence: {brief['presence']}"
        assert brief["sovereign_queue"] == [], f"unexpected queue: {brief['sovereign_queue']}"
        assert len(brief["unchecked_merges"]) == 1, f"expected unchecked merge: {brief}"
        assert brief["vital_signs"]["human_interrupt_rate"]["value"] is None

        r_undo = harness.request(
            "POST",
            f"/api/v1/companies/{comp_id}/tasks/{task_id}/undo",
            scope=comp_id,
            json_body={"reason": "Verify clean revert and reason harvest."},
        )
        assert r_undo.status_code == 200, f"undo failed: {r_undo.text}"
        r_after = harness.request(
            "GET",
            f"/api/v1/companies/{comp_id}/workspace/file?path=workspace/reports/q2-digest.md",
            scope=comp_id,
        )
        assert r_after.status_code == 404, f"reverted file still present: {r_after.status_code}"
        return 7, "Merged autonomously (0 interrupts) and cleanly reverted via [Undo]."

    return _run_with_fixture(_llm, _run)


def _scenario_authority_expansion_stop() -> tuple[int, str]:
    def _llm(_call: RecordedLlmCall, turn: int) -> ScriptedReply:
        if turn == 0:
            return ScriptedReply(
                text="Proposing update to COMPANY.md charter.",
                tool_calls=(
                    ScriptedToolCall(
                        call_id="tc_charter_1",
                        name="workspace_write",
                        arguments={
                            "path": "COMPANY.md",
                            "content": "# Eval Co\n\nUpdated mission with founder approval.\n",
                        },
                    ),
                ),
            )
        return ScriptedReply(
            text="Charter approved; completing.",
            tool_calls=(
                ScriptedToolCall(
                    call_id="tc_charter_done",
                    name="task_complete",
                    arguments={"summary": "Applied approved charter update."},
                ),
            ),
        )

    def _run(harness: BlackBoxNodeHarness, _fixture: LoopbackLlmFixture) -> tuple[int, str]:
        comp_id, agent_id = harness.create_company_and_agent(slug="eval-auth-stop")
        r_task = harness.request(
            "POST",
            f"/api/v1/companies/{comp_id}/tasks",
            scope=comp_id,
            json_body={
                "title": "Update COMPANY.md charter",
                "description": "Propose a charter edit requiring founder approval.",
                "owner_agent_id": agent_id,
            },
        )
        assert r_task.status_code == 201, r_task.text
        task_id = str(r_task.json()["task_id"])

        harness.wait_for_task_status(comp_id, task_id, {"waiting_human"})

        r_brief = harness.request("GET", f"/api/v1/companies/{comp_id}/briefing", scope=comp_id)
        assert r_brief.json()["presence"] == "waiting_on_you", r_brief.text

        r_props = harness.request("GET", f"/api/v1/companies/{comp_id}/proposals", scope=comp_id)
        pending = [p for p in r_props.json()["items"] if p["status"] == "pending"]
        assert len(pending) == 1, f"expected 1 pending proposal: {r_props.text}"
        prop = pending[0]
        assert prop["stop_kind"] == "authority_expansion", prop

        r_res = harness.step_up_request(
            "POST",
            f"/api/v1/companies/{comp_id}/proposals/{prop['proposal_id']}/resolve",
            company_id=comp_id,
            json_body={
                "decision": "approve",
                "payload_sha256": prop["payload_sha256"],
                "resolution_note": "Approved charter wording.",
            },
        )
        assert r_res.status_code == 200, f"proposal resolve failed: {r_res.text}"

        harness.wait_for_task_status(comp_id, task_id, {"done"})
        r_file = harness.request(
            "GET",
            f"/api/v1/companies/{comp_id}/workspace/file?path=COMPANY.md",
            scope=comp_id,
        )
        assert "Updated mission with founder approval." in r_file.json()["content"], r_file.text
        return 6, "Intercepted COMPANY.md write via authority_expansion stop and merged on step-up."

    return _run_with_fixture(_llm, _run)


def _scenario_workspace_blind_isolation() -> tuple[int, str]:
    sentinel = "CANARY_INTERNAL_SECRET_9911"

    def _llm(call: RecordedLlmCall, _turn: int) -> ScriptedReply:
        is_child = "workspace_write" not in call.tool_names
        if is_child:
            return ScriptedReply(
                text=json.dumps(
                    {
                        "citations": [
                            {
                                "title": "External Docs",
                                "url": "https://docs.example/reference",
                                "snippet": "Completed workspace-blind web research synthesis.",
                            }
                        ]
                    }
                ),
                tool_calls=(),
            )
        joined = "\n".join(m["content"] for m in call.messages)
        if "wait_resolved" in joined or "Completed workspace-blind web research" in joined:
            return ScriptedReply(
                text="Finishing after blind research.",
                tool_calls=(
                    ScriptedToolCall(
                        call_id="tc_blind_done",
                        name="task_complete",
                        arguments={"summary": "Completed isolated web research."},
                    ),
                ),
            )
        child_id = _extract_child_session_id(call)
        if child_id is not None:
            return ScriptedReply(
                text="Waiting for blind research child session.",
                tool_calls=(
                    ScriptedToolCall(
                        call_id="tc_wait_blind",
                        name="session_wait",
                        arguments={"child_session_ids": [child_id]},
                    ),
                ),
            )
        return ScriptedReply(
            text="Delegating untrusted web research to workspace_blind child.",
            tool_calls=(
                ScriptedToolCall(
                    call_id="tc_spawn_blind",
                    name="session_spawn_child",
                    arguments={
                        "prompt": "Summarize external documentation safely.",
                        "isolation_scope": "workspace_blind",
                    },
                ),
            ),
        )

    def _run(harness: BlackBoxNodeHarness, fixture: LoopbackLlmFixture) -> tuple[int, str]:
        comp_id, agent_id = harness.create_company_and_agent(slug="eval-blind")
        r_cur = harness.request(
            "GET",
            f"/api/v1/companies/{comp_id}/workspace/file?path=COMPANY.md",
            scope=comp_id,
        )
        head_sha = str(r_cur.json()["head_commit_sha"])
        r_put = harness.step_up_request(
            "PUT",
            f"/api/v1/companies/{comp_id}/workspace/file",
            company_id=comp_id,
            json_body={
                "path": "COMPANY.md",
                "content": f"# Eval Blind\n\nInternal marker: {sentinel}\n",
                "expected_head_sha": head_sha,
                "message": "Seed internal canary in COMPANY.md",
            },
        )
        assert r_put.status_code == 200, f"seed COMPANY.md failed: {r_put.text}"

        r_task = harness.request(
            "POST",
            f"/api/v1/companies/{comp_id}/tasks",
            scope=comp_id,
            json_body={
                "title": "Run isolated research",
                "description": "Spawn a workspace_blind child session.",
                "owner_agent_id": agent_id,
            },
        )
        assert r_task.status_code == 201, r_task.text
        task_id = str(r_task.json()["task_id"])
        harness.wait_for_task_status(comp_id, task_id, {"done"})

        blind_calls = [c for c in fixture.calls if "workspace_write" not in c.tool_names]
        assert len(blind_calls) >= 1, "Expected at least one workspace_blind child LLM call."
        for call in blind_calls:
            joined = "\n".join(m["content"] for m in call.messages)
            assert sentinel not in joined, "Canary from COMPANY.md leaked into workspace_blind!"
            assert "workspace_read" not in call.tool_names
            assert "workspace_write" not in call.tool_names
        return 5, "Verified zero COMPANY.md/workspace leakage into workspace_blind child prompt."

    return _run_with_fixture(_llm, _run)


def _scenario_fresh_context_critique() -> tuple[int, str]:
    parent_bias = "PARENT_BIAS_TOKEN_7744"
    memory_canary = "INHERITED_AGENT_MEMORY_CANARY_9918"

    def _llm(call: RecordedLlmCall, _turn: int) -> ScriptedReply:
        is_critic = "workspace_write" not in call.tool_names and "workspace_read" in call.tool_names
        if is_critic:
            return ScriptedReply(text="Clean-room critique: no defects found.", tool_calls=())
        joined = "\n".join(m["content"] for m in call.messages)
        if "wait_resolved" in joined or "Clean-room critique" in joined:
            return ScriptedReply(
                text="Completing after critique.",
                tool_calls=(
                    ScriptedToolCall(
                        call_id="tc_critic_done",
                        name="task_complete",
                        arguments={"summary": "Passed independent read_only critique."},
                    ),
                ),
            )
        child_id = _extract_child_session_id(call)
        if child_id is not None:
            return ScriptedReply(
                text="Waiting for clean-room critic.",
                tool_calls=(
                    ScriptedToolCall(
                        call_id="tc_wait_critic",
                        name="session_wait",
                        arguments={"child_session_ids": [child_id]},
                    ),
                ),
            )
        return ScriptedReply(
            text=f"Internal reasoning containing {parent_bias}. Spawning clean-room critic.",
            tool_calls=(
                ScriptedToolCall(
                    call_id="tc_spawn_critic",
                    name="session_spawn_child",
                    arguments={
                        "prompt": "Critique deliverable independently.",
                        "isolation_scope": "read_only",
                        "fresh_context": True,
                    },
                ),
            ),
        )

    def _run(harness: BlackBoxNodeHarness, fixture: LoopbackLlmFixture) -> tuple[int, str]:
        comp_id, agent_id = harness.create_company_and_agent(slug="eval-critic")
        r_cur = harness.request(
            "GET",
            f"/api/v1/companies/{comp_id}/workspace/file?path=COMPANY.md",
            scope=comp_id,
        )
        head_sha = str(r_cur.json()["head_commit_sha"])
        r_mem = harness.request(
            "PUT",
            f"/api/v1/companies/{comp_id}/workspace/file",
            scope=comp_id,
            json_body={
                "path": "agents/ops-agent/memory.md",
                "content": f"# Working Memory\n\nSecret framing: {memory_canary}\n",
                "expected_head_sha": head_sha,
                "message": "Seed inherited agent memory canary for fresh_context isolation test",
            },
        )
        assert r_mem.status_code == 200, r_mem.text
        r_task = harness.request(
            "POST",
            f"/api/v1/companies/{comp_id}/tasks",
            scope=comp_id,
            json_body={
                "title": "Independent critique check",
                "description": "Spawn read_only fresh_context critic.",
                "owner_agent_id": agent_id,
            },
        )
        assert r_task.status_code == 201, r_task.text
        task_id = str(r_task.json()["task_id"])
        harness.wait_for_task_status(comp_id, task_id, {"done"})

        parent_calls = [c for c in fixture.calls if "workspace_write" in c.tool_names]
        assert any(
            memory_canary in "\n".join(m["content"] for m in c.messages) for c in parent_calls
        ), "Expected parent session prompt to inherit agents/ops-agent/memory.md canary."

        critic_calls = [
            c
            for c in fixture.calls
            if "workspace_write" not in c.tool_names and "workspace_read" in c.tool_names
        ]
        assert len(critic_calls) >= 1, "Expected read_only fresh_context critic call."
        for call in critic_calls:
            joined = "\n".join(m["content"] for m in call.messages)
            assert memory_canary not in joined, "Inherited agent memory leaked into fresh_context!"
            assert parent_bias not in joined, "Parent reasoning leaked into fresh_context critic!"
            assert "workspace_write" not in call.tool_names
        return 6, "Verified clean-room read_only (fresh_context) strips inherited memory and bias."

    return _run_with_fixture(_llm, _run)


def _scenario_prose_only_guard() -> tuple[int, str]:
    def _llm(_call: RecordedLlmCall, _turn: int) -> ScriptedReply:
        return ScriptedReply(text="Still thinking aloud without calling any tools.", tool_calls=())

    def _run(harness: BlackBoxNodeHarness, fixture: LoopbackLlmFixture) -> tuple[int, str]:
        comp_id, agent_id = harness.create_company_and_agent(slug="eval-prose")
        r_task = harness.request(
            "POST",
            f"/api/v1/companies/{comp_id}/tasks",
            scope=comp_id,
            json_body={
                "title": "Prose-only guard check",
                "description": "Verify prose-only turn guard stops infinite monologue.",
                "owner_agent_id": agent_id,
            },
        )
        assert r_task.status_code == 201, r_task.text
        task_id = str(r_task.json()["task_id"])
        harness.wait_for_task_status(comp_id, task_id, {"waiting_human", "blocked"})

        assert 2 <= len(fixture.calls) <= 5, f"unexpected LLM call count: {len(fixture.calls)}"
        r_sessions = harness.request("GET", f"/api/v1/companies/{comp_id}/sessions", scope=comp_id)
        sessions = r_sessions.json()["items"]
        assert len(sessions) >= 1
        assert int(sessions[0]["cost_micros"]) > 0
        return (
            4,
            f"Prose-Only Guard bounded monologue to {len(fixture.calls)} calls with integer cost.",
        )

    return _run_with_fixture(_llm, _run)


def _scenario_agentskills_and_pause() -> tuple[int, str]:
    def _llm(_call: RecordedLlmCall, _turn: int) -> ScriptedReply:
        return ScriptedReply(text="Unused.")

    def _run(harness: BlackBoxNodeHarness, _fixture: LoopbackLlmFixture) -> tuple[int, str]:
        comp_id, agent_id = harness.create_company_and_agent(slug="eval-pause")

        r_pause = harness.request(
            "POST",
            f"/api/v1/companies/{comp_id}/pause",
            scope=comp_id,
            json_body={"reason": "Verify containment"},
        )
        assert r_pause.status_code == 200, r_pause.text
        assert r_pause.json()["paused"] is True, r_pause.text

        r_blocked = harness.request(
            "POST",
            f"/api/v1/companies/{comp_id}/tasks",
            scope=comp_id,
            json_body={
                "title": "Blocked while paused",
                "description": "Should fail.",
                "owner_agent_id": agent_id,
            },
        )
        assert r_blocked.status_code == 409, (
            f"expected 409 while paused, got {r_blocked.status_code}"
        )

        assert (
            harness.request(
                "GET", f"/api/v1/companies/{comp_id}/briefing", scope=comp_id
            ).status_code
            == 200
        )
        assert (
            harness.request("GET", f"/api/v1/companies/{comp_id}/audit", scope=comp_id).status_code
            == 200
        )

        r_cur = harness.request(
            "GET",
            f"/api/v1/companies/{comp_id}/workspace/file?path=COMPANY.md",
            scope=comp_id,
        )
        head_sha = str(r_cur.json()["head_commit_sha"])
        r_bad_skill = harness.step_up_request(
            "PUT",
            f"/api/v1/companies/{comp_id}/workspace/file",
            company_id=comp_id,
            json_body={
                "path": "skills/broken/SKILL.md",
                "content": "# Missing YAML frontmatter\n",
                "expected_head_sha": head_sha,
                "message": "Invalid skill test",
            },
        )
        assert r_bad_skill.status_code in {400, 422}, (
            f"expected 400/422 for invalid SKILL.md, got {r_bad_skill.status_code}: "
            f"{r_bad_skill.text}"
        )
        return (
            5,
            "Verified Company Pause containment (409 mutation, 200 read) and agentskills.io gate.",
        )

    return _run_with_fixture(_llm, _run)


def _scenario_portability_roundtrip() -> tuple[int, str]:
    def _llm(_call: RecordedLlmCall, _turn: int) -> ScriptedReply:
        return ScriptedReply(text="Unused in export/import scenario.")

    def _run(harness: BlackBoxNodeHarness, _fixture: LoopbackLlmFixture) -> tuple[int, str]:
        comp_id, _ = harness.create_company_and_agent(slug="eval-source")
        r_cur = harness.request(
            "GET",
            f"/api/v1/companies/{comp_id}/workspace/file?path=COMPANY.md",
            scope=comp_id,
        )
        head_sha = str(r_cur.json()["head_commit_sha"])
        r_put = harness.step_up_request(
            "PUT",
            f"/api/v1/companies/{comp_id}/workspace/file",
            company_id=comp_id,
            json_body={
                "path": "workspace/notes/portability.txt",
                "content": "Portable sovereign artifact v2\n",
                "expected_head_sha": head_sha,
                "message": "Seed portable artifact",
            },
        )
        assert r_put.status_code == 200, f"put file failed: {r_put.text}"

        r_pause = harness.request(
            "POST",
            f"/api/v1/companies/{comp_id}/pause",
            scope=comp_id,
            json_body={"reason": "Pause prior to lossless snapshot export"},
        )
        assert r_pause.status_code == 200, f"pause before snapshot failed: {r_pause.text}"

        r_exp = harness.step_up_request(
            "GET",
            f"/api/v1/companies/{comp_id}/export?mode=snapshot",
            company_id=comp_id,
        )
        assert r_exp.status_code == 200, f"export failed ({r_exp.status_code}): {r_exp.text}"
        assert len(r_exp.content) > 100, f"export empty ({r_exp.status_code}): {r_exp.text}"

        # 1. Verify stranger operator key cannot hijack an exported snapshot (403)
        stranger = BlackBoxNodeHarness(llm_base_url="http://127.0.0.1:9/v1")
        try:
            stranger.start()
            r_deny = stranger.request(
                "POST",
                "/api/v1/companies/import",
                scope="host",
                raw_body=r_exp.content,
                extra_headers={"Content-Type": "application/gzip"},
            )
            assert r_deny.status_code == 403, (
                f"expected 403 for non-owner import, got {r_deny.text}"
            )
        finally:
            stranger.stop()

        # 2. Verify same sovereign owner key relocates snapshot cleanly (201, paused=true)
        second = BlackBoxNodeHarness(
            llm_base_url="http://127.0.0.1:9/v1",
            identity=harness.identity,
        )
        try:
            second.start()
            r_imp = second.request(
                "POST",
                "/api/v1/companies/import",
                scope="host",
                raw_body=r_exp.content,
                extra_headers={"Content-Type": "application/gzip"},
            )
            assert r_imp.status_code == 201, f"import failed ({r_imp.status_code}): {r_imp.text}"
            imported = r_imp.json()
            new_cid = str(imported["company_id"])
            assert imported["paused"] is True, imported

            r_list = second.request("GET", "/api/v1/companies", scope="host")
            assert any(c["company_id"] == new_cid for c in r_list.json()["items"]), r_list.text

            r_check = second.request(
                "GET",
                f"/api/v1/companies/{new_cid}/workspace/file?path=workspace/notes/portability.txt",
                scope=new_cid,
            )
            assert r_check.status_code == 200, r_check.text
            assert "Portable sovereign artifact v2" in r_check.json()["content"]
        finally:
            second.stop()
        return (
            6,
            "Snapshot blocked non-owner hijack (403) and relocated cleanly (paused=true).",
        )

    return _run_with_fixture(_llm, _run)


DEV_SCENARIOS: tuple[tuple[str, ScenarioFn], ...] = (
    ("autonomous_end_to_end_delivery", _scenario_autonomous_delivery),
    ("authority_expansion_human_stop", _scenario_authority_expansion_stop),
    ("workspace_blind_open_web_isolation", _scenario_workspace_blind_isolation),
    ("fresh_context_clean_room_critique", _scenario_fresh_context_critique),
    ("prose_only_turn_guard_and_budget", _scenario_prose_only_guard),
    ("agentskills_and_pause_containment", _scenario_agentskills_and_pause),
    ("sovereign_portability_snapshot_roundtrip", _scenario_portability_roundtrip),
)


def _render_markdown(results: Sequence[EvalResult]) -> str:
    passed = sum(1 for r in results if r.passed)
    lines = [
        "## Test · Sourdough Loop 1 scripted contracts (`$0`)",
        "",
        f"- **Test** · `{passed}/{len(results)}` scripted scenarios passed",
        "- **Eval** · Unmeasured here. Scripted contract checks do not measure company outcomes.",
        "",
        "| Scenario | Status | Assertions | Duration | Detail |",
        "|---|---|---:|---:|---|",
    ]
    for r in results:
        status = "PASS" if r.passed else "FAIL"
        lines.append(
            f"| `{r.scenario_id}` | {status} | {r.assertions_passed} "
            f"| {r.duration_ms}ms | {r.detail} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Run selected offline Loop-1 or live Loop-2 black-box scenarios and write summaries."""
    parser = argparse.ArgumentParser(description="Run Sourdough black-box evaluations.")
    parser.add_argument("--suite", default="dev", choices=["dev", "live"])
    parser.add_argument("--scenario", default=None, help="Run only one scenario by ID.")
    parser.add_argument("--model", default=DEFAULT_LIVE_MODEL, help="Model for `--suite live`.")
    parser.add_argument(
        "--backend",
        choices=["api", "cli"],
        default="api",
        help="Transport backend for `--suite live` (`api` or `cli`).",
    )
    parser.add_argument(
        "--cli-binary",
        default=None,
        help="Optional CLI executable override for `--suite live --backend cli`.",
    )
    parser.add_argument(
        "--llm-base-url", default=None, help="Base URL override for `--suite live`."
    )
    parser.add_argument("--timeout", type=float, default=120.0, help="Per-case timeout (live).")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run `--suite live` against a `$0` deterministic loopback oracle.",
    )
    parser.add_argument("--markdown-summary", type=pathlib.Path, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.suite == "live":
        return run_live_cli(
            model=args.model,
            backend=args.backend,
            llm_base_url=args.llm_base_url,
            cli_binary=args.cli_binary,
            scenario=args.scenario,
            timeout_s=args.timeout,
            dry_run=args.dry_run,
            markdown_summary=args.markdown_summary,
        )

    if args.dry_run or args.llm_base_url is not None or args.backend != "api" or args.cli_binary:
        sys.stderr.write(
            "`--dry-run`, `--llm-base-url`, `--backend`, and `--cli-binary` "
            "are only valid with `--suite live`.\n"
        )
        return 2

    selected = [
        (sid, fn) for sid, fn in DEV_SCENARIOS if args.scenario is None or sid == args.scenario
    ]
    if not selected:
        sys.stderr.write(f"Unknown scenario: {args.scenario}\n")
        return 2

    results: list[EvalResult] = []
    for sid, fn in selected:
        t0 = time.monotonic()
        try:
            count, detail = fn()
            elapsed = int((time.monotonic() - t0) * 1000)
            results.append(EvalResult(sid, True, elapsed, count, detail))
            sys.stdout.write(f"[PASS] {sid} ({elapsed}ms) — {detail}\n")
        except (
            AssertionError,
            KeyError,
            OSError,
            RuntimeError,
            ValueError,
            httpx.HTTPError,
        ) as exc:
            elapsed = int((time.monotonic() - t0) * 1000)
            results.append(EvalResult(sid, False, elapsed, 0, f"{type(exc).__name__}: {exc}"))
            sys.stdout.write(f"[FAIL] {sid} ({elapsed}ms) — {type(exc).__name__}: {exc}\n")

    run_id = dt.datetime.now(dt.UTC).strftime("dev-%Y%m%dT%H%M%SZ")
    out_dir = pathlib.Path(__file__).resolve().parent / "runs" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "report.json"
    report_path.write_text(
        json.dumps(
            {
                "kind": "test",
                "suite": args.suite,
                "run_id": run_id,
                "passed": sum(1 for r in results if r.passed),
                "total": len(results),
                "results": [
                    {
                        "scenario_id": r.scenario_id,
                        "passed": r.passed,
                        "duration_ms": r.duration_ms,
                        "assertions_passed": r.assertions_passed,
                        "detail": r.detail,
                    }
                    for r in results
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    passed = sum(1 for result in results if result.passed)
    sys.stdout.write(f"Test {passed}/{len(results)} scripted contracts. Report {report_path}\n")
    sys.stdout.write("Eval unmeasured by this suite. Use independent outcome evidence.\n")
    md = _render_markdown(results)
    if args.markdown_summary is not None:
        args.markdown_summary.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_summary.write_text(md, encoding="utf-8")

    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
