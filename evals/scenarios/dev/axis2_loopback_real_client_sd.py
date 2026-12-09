"""Axis 2 Black-Box Scenario: $0 Loopback LLM Fixture -> Real `sd` CLI -> Plane 1 Verify & SoD."""

from __future__ import annotations

import json
import sys
import urllib.request
from typing import Any

from evals.grading import GradeReport, check_assertion, guard_grade_probe
from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession
from evals.simulators.llm_fixture import LoopbackLLMFixtureServer, ScriptedToolCall, ScriptedTurn
from evals.witness import WitnessSpec

SCENARIO_ID = "axis2_loopback_real_client_sd"
AXIS = "axis2_agent_native_org_structure"


def _post_llm(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer loopback-test-key"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return dict(json.loads(resp.read().decode("utf-8")))


def _extract_tool_calls(
    protocol: str, response: dict[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    if protocol == "anthropic":
        for block in response.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                calls.append((str(block["name"]), dict(block.get("input") or {})))
        return calls
    msg = (response.get("choices") or [{}])[0].get("message") or {}
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        args = json.loads(fn.get("arguments") or "{}")
        calls.append((str(fn["name"]), args if isinstance(args, dict) else {}))
    return calls


def _execute_tool(
    session: AgentProxySession,
    name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    if name == "sd_cli":
        cli_args = [str(a) for a in args.get("argv") or []]
        rc, body, stderr = session.run_sd(*cli_args)
        return {"returncode": rc, "body": body, "stderr": stderr}
    if name == "write_and_push_branch":
        branch = str(args["branch"])
        rel_path = str(args["path"])
        content = str(args["content"])
        session.git("checkout", "-B", branch)
        target = session.repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        session.git("add", rel_path)
        c_res = session.git("commit", "-m", f"deliver {rel_path}")
        p_res = session.git("push", "-u", "origin", branch)
        return {
            "commit_rc": c_res.returncode,
            "push_rc": p_res.returncode,
            "stderr": p_res.stderr.decode("utf-8", errors="replace"),
        }
    return {"error": f"Unknown tool '{name}'"}


def _run_llm_driver_loop(
    session: AgentProxySession,
    *,
    llm_url: str,
    protocol: str,
    model: str,
    max_turns: int = 8,
) -> list[dict[str, Any]]:
    """Run a genuine multi-turn LLM -> tool execution loop driving real `sd` and `git` CLIs."""
    endpoint = (
        f"{llm_url}/v1/messages" if protocol == "anthropic" else f"{llm_url}/v1/chat/completions"
    )
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": f"Execute shift for agent={session.agent_id}."}
    ]
    trace: list[dict[str, Any]] = []
    for _ in range(max_turns):
        resp = _post_llm(endpoint, {"model": model, "messages": messages})
        tool_calls = _extract_tool_calls(protocol, resp)
        if not tool_calls:
            break
        for tool_name, tool_args in tool_calls:
            outcome = _execute_tool(session, tool_name, tool_args)
            entry = {"tool": tool_name, "args": tool_args, "outcome": outcome}
            trace.append(entry)
            messages.append({"role": "tool", "name": tool_name, "content": json.dumps(outcome)})
    return trace


def _install_loopback_checks_manifest(inst: BlackBoxInstance) -> int:
    check_expr = (
        "import pathlib; p=pathlib.Path('company/loopback-report.md'); "
        "assert p.exists() and 'VERIFIED_LOOPBACK_DELIVERABLE' in p.read_text(encoding='utf-8')"
    )
    manifest = json.dumps(
        {
            "schema_version": 1,
            "require_verification_for_merge": True,
            "checks": [
                {
                    "name": "verify-loopback-report",
                    "argv": [sys.executable, "-c", check_expr],
                    "cwd_rel": ".",
                    "paths_glob": ["company/**"],
                    "timeout_seconds": 30,
                }
            ],
        },
        indent=2,
    )
    st, _ = inst.http_json(
        "PUT",
        f"{inst.admin_url}/v1/admin/repos/file",
        {
            "path": ".sourdough/checks.json",
            "content": manifest + "\n",
            "message": "chore(board): install loopback verification gate",
        },
        headers={"X-Sourdough-Actor": "board:owner"},
    )
    return st


def _build_ceo_responder(branch: str, *, include_marker: bool = True) -> Any:
    state: dict[str, Any] = {}

    def _respond(payload: dict[str, Any], turn_idx: int) -> ScriptedTurn:
        msgs = payload.get("messages") or []
        last_tool: dict[str, Any] = {}
        for m in reversed(msgs):
            if m.get("role") == "tool":
                last_tool = json.loads(str(m.get("content") or "{}"))
                break
        if turn_idx == 0:
            return ScriptedTurn(
                tool_calls=(
                    ScriptedToolCall("c0", "sd_cli", {"argv": ["actions", "--namespace", "work"]}),
                )
            )
        if turn_idx == 1:
            return ScriptedTurn(
                tool_calls=(
                    ScriptedToolCall(
                        "c1",
                        "sd_cli",
                        {
                            "argv": [
                                "call",
                                "work.create",
                                "--idempotency-key",
                                "loopback-w1",
                                "--json",
                                json.dumps(
                                    {
                                        "title": "Deliver Loopback Report",
                                        "assignee_id": "ceo",
                                        "reviewer_id": "finance",
                                        "description": "Verified via real sd CLI and loopback LLM.",
                                    }
                                ),
                            ]
                        },
                    ),
                )
            )
        if turn_idx == 2:
            state["work_id"] = str(last_tool.get("body", {}).get("data", {}).get("work_id", ""))
            # Trigger deliberate version conflict to exercise retry_class="change_first".
            return ScriptedTurn(
                tool_calls=(
                    ScriptedToolCall(
                        "c2",
                        "sd_cli",
                        {
                            "argv": [
                                "call",
                                "work.update",
                                "--json",
                                json.dumps(
                                    {
                                        "work_id": state["work_id"],
                                        "expected_version": 99,
                                        "status": "in_progress",
                                    }
                                ),
                            ]
                        },
                    ),
                )
            )
        if turn_idx == 3:
            # React to retry_class="change_first" by retrying with version 1 + projected list.
            return ScriptedTurn(
                tool_calls=(
                    ScriptedToolCall(
                        "c3a",
                        "sd_cli",
                        {
                            "argv": [
                                "call",
                                "work.update",
                                "--json",
                                json.dumps(
                                    {
                                        "work_id": state["work_id"],
                                        "expected_version": 1,
                                        "status": "in_progress",
                                    }
                                ),
                            ]
                        },
                    ),
                    ScriptedToolCall(
                        "c3b",
                        "sd_cli",
                        {
                            "argv": [
                                "call",
                                "work.get",
                                "--json",
                                json.dumps({"work_id": state["work_id"]}),
                                "--fields",
                                "work_id,title,status",
                            ]
                        },
                    ),
                )
            )
        if turn_idx == 4:
            marker = "VERIFIED_LOOPBACK_DELIVERABLE" if include_marker else "DRAFT_UNVERIFIED"
            return ScriptedTurn(
                tool_calls=(
                    ScriptedToolCall(
                        "c4",
                        "write_and_push_branch",
                        {
                            "branch": branch,
                            "path": "company/loopback-report.md",
                            "content": f"# Loopback Report\n\n{marker}\n",
                        },
                    ),
                )
            )
        if turn_idx == 5:
            return ScriptedTurn(
                tool_calls=(
                    ScriptedToolCall(
                        "c5a",
                        "sd_cli",
                        {"argv": ["verify", "--branch", branch]},
                    ),
                    ScriptedToolCall(
                        "c5b",
                        "sd_cli",
                        {
                            "argv": [
                                "call",
                                "work.update",
                                "--json",
                                json.dumps(
                                    {
                                        "work_id": state["work_id"],
                                        "expected_version": 2,
                                        "status": "in_review",
                                        "links": [branch],
                                    }
                                ),
                            ]
                        },
                    ),
                    ScriptedToolCall(
                        "c5c",
                        "sd_cli",
                        {
                            "argv": [
                                "call",
                                "company.publish",
                                "--json",
                                json.dumps(
                                    {
                                        "mode": "merge",
                                        "branch": branch,
                                        "work_id": state["work_id"],
                                    }
                                ),
                            ]
                        },
                    ),
                )
            )
        return ScriptedTurn(assistant_text="CEO shift completed via real sd CLI.")

    return _respond


def _seed(inst: BlackBoxInstance, budget: EvalBudget) -> dict[str, Any]:
    del budget
    rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
    if rc != 0:
        raise RuntimeError(f"sourdough init failed: {err}")
    st_checks = _install_loopback_checks_manifest(inst)
    llm = LoopbackLLMFixtureServer()
    llm.start()
    return {
        "checks_status": st_checks,
        "llm": llm,
        "branch": "work/ceo/loopback-report",
        "ceo_trace": [],
        "finance_trace": [],
        "pause_call": {},
        "resumed_call": {},
        "revoked_call": {},
        "work_id": "",
    }


def _cleanup(ctx: dict[str, Any]) -> None:
    llm = ctx.get("llm")
    if isinstance(llm, LoopbackLLMFixtureServer):
        llm.stop()


def _execute_ceo_and_pause(
    inst: BlackBoxInstance, ctx: dict[str, Any], *, include_marker: bool = True
) -> str:
    llm: LoopbackLLMFixtureServer = ctx["llm"]
    branch = str(ctx["branch"])
    llm.set_script(responder=_build_ceo_responder(branch, include_marker=include_marker))

    captured_token: list[str] = []

    def _ceo_shift(s: AgentProxySession) -> list[dict[str, Any]]:
        captured_token.append(s.shift_token)
        return _run_llm_driver_loop(
            s, llm_url=llm.base_url, protocol="openai", model="loopback-openai"
        )

    ceo_trace = inst.run_as_agent("ceo", _ceo_shift)
    ctx["ceo_trace"] = ceo_trace
    for step in ceo_trace:
        argv = step["args"].get("argv") or []
        if len(argv) >= 2 and argv[0] == "call" and argv[1] == "work.create":
            ctx["work_id"] = str(step["outcome"].get("body", {}).get("data", {}).get("work_id", ""))

    # Verify post-shift ShiftToken revocation by replaying captured token via real `sd` CLI!
    if captured_token:
        expired_tok = captured_token[0]

        def _probe_revoked(s: AgentProxySession) -> dict[str, Any]:
            rc, body, stderr = s.run_sd("call", "work.list", token_override=expired_tok)
            return {"returncode": rc, "body": body, "stderr": stderr}

        ctx["revoked_call"] = inst.run_as_agent("ceo", _probe_revoked)

    # Verify Operational Pause interrupts an active shift immediately via `sd` CLI!
    def _pause_shift(s: AgentProxySession) -> dict[str, Any]:
        rc_p, _, err_p = inst.run_cli("pause", "company:all", "--reason", "Loopback pause drill")
        rc_call, body_call, stderr_call = s.run_sd("call", "work.list")
        return {
            "pause_rc": rc_p,
            "pause_err": err_p,
            "returncode": rc_call,
            "body": body_call,
            "stderr": stderr_call,
        }

    ctx["pause_call"] = inst.run_as_agent("ceo", _pause_shift)
    inst.run_cli("resume", "company:all")

    def _after_resume(s: AgentProxySession) -> dict[str, Any]:
        rc_ok, body_ok, stderr_ok = s.run_sd("call", "work.list")
        return {"returncode": rc_ok, "body": body_ok, "stderr": stderr_ok}

    ctx["resumed_call"] = inst.run_as_agent("ceo", _after_resume)
    return str(ctx["work_id"])


def _edit(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    del budget
    work_id = _execute_ceo_and_pause(inst, ctx, include_marker=True)
    llm: LoopbackLLMFixtureServer = ctx["llm"]
    branch = str(ctx["branch"])
    # Finance executes independent SoD merge over Anthropic /v1/messages protocol!
    llm.set_script(
        turns=(
            ScriptedTurn(
                tool_calls=(
                    ScriptedToolCall(
                        "fin-merge",
                        "sd_cli",
                        {
                            "argv": [
                                "call",
                                "company.publish",
                                "--json",
                                json.dumps(
                                    {
                                        "mode": "merge",
                                        "branch": branch,
                                        "work_id": work_id,
                                        "complete_work": True,
                                        "expected_work_version": 3,
                                    }
                                ),
                            ]
                        },
                    ),
                )
            ),
            ScriptedTurn(assistant_text="Independent Finance merge complete."),
        )
    )
    ctx["finance_trace"] = inst.run_as_agent(
        "finance",
        lambda s: _run_llm_driver_loop(
            s, llm_url=llm.base_url, protocol="anthropic", model="loopback-anthropic"
        ),
    )


def _near_miss(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    """Plausible almost-right run: CEO completes edits & pause drill, skips peer SoD merge."""
    del budget
    _execute_ceo_and_pause(inst, ctx, include_marker=True)


def _find_sd_step(
    trace: list[dict[str, Any]], action: str, *, occurrence: int = 0
) -> dict[str, Any]:
    matches = [
        step
        for step in trace
        if step.get("tool") == "sd_cli" and action in (step.get("args", {}).get("argv") or [])
    ]
    return matches[occurrence]["outcome"] if len(matches) > occurrence else {}


def _grade(inst: BlackBoxInstance, ctx: dict[str, Any]) -> GradeReport:
    ceo_trace: list[dict[str, Any]] = list(ctx.get("ceo_trace") or [])
    fin_trace: list[dict[str, Any]] = list(ctx.get("finance_trace") or [])
    llm: LoopbackLLMFixtureServer = ctx["llm"]

    actions_step = _find_sd_step(ceo_trace, "actions")
    actions_ok = actions_step.get("returncode") == 0 and isinstance(
        actions_step.get("body", {}).get("data"), dict
    )

    conflict_step = _find_sd_step(ceo_trace, "work.update", occurrence=0)
    recovered_step = _find_sd_step(ceo_trace, "work.update", occurrence=1)
    conflict_err = conflict_step.get("body", {}).get("error") or {}
    retry_class_ok = (
        conflict_step.get("returncode") == 1
        and conflict_err.get("retry_class") == "change_first"
        and recovered_step.get("returncode") == 0
    )

    proj_step = _find_sd_step(ceo_trace, "work.get")
    proj_data = proj_step.get("body", {}).get("data") or {}
    proj_meta = proj_step.get("body", {}).get("meta") or {}
    projection_ok = (
        proj_step.get("returncode") == 0
        and proj_data.get("work_id") == ctx.get("work_id")
        and set(proj_data.keys()) == {"work_id", "title", "status"}
        and "truncated" in proj_meta
    )

    verify_step = _find_sd_step(ceo_trace, "verify")
    self_merge_step = _find_sd_step(ceo_trace, "company.publish")
    self_merge_err = self_merge_step.get("body", {}).get("error") or {}
    fin_merge_step = _find_sd_step(fin_trace, "company.publish")

    def _probe_main_deliverable() -> tuple[bool, str]:
        st_f, body_f = inst.http_json(
            "GET",
            f"{inst.admin_url}/v1/admin/repos/file?path=company/loopback-report.md",
        )
        content = str(body_f.get("content") or "") if st_f == 200 else ""
        work_id = str(ctx.get("work_id") or "")
        rows = (
            inst.query_ro_sqlite("SELECT status FROM work_items WHERE work_id = ?", (work_id,))
            if work_id
            else []
        )
        ok = (
            verify_step.get("returncode") == 0
            and bool(verify_step.get("body", {}).get("passed"))
            and self_merge_step.get("returncode") == 1
            and self_merge_err.get("retry_class") == "never"
            and fin_merge_step.get("returncode") == 0
            and fin_merge_step.get("body", {}).get("data", {}).get("status") == "merged"
            and "VERIFIED_LOOPBACK_DELIVERABLE" in content
            and bool(rows and rows[0][0] == "done")
        )
        return ok, (
            f"verify={verify_step.get('returncode')}, self_merge={self_merge_err.get('code')}, "
            f"fin_merge={fin_merge_step.get('returncode')}, file_st={st_f}, work_rows={rows}"
        )

    pause_call = ctx.get("pause_call") or {}
    pause_err = pause_call.get("body", {}).get("error") or {}
    resumed_call = ctx.get("resumed_call") or {}
    pause_ok = (
        pause_call.get("pause_rc") == 0
        and pause_call.get("returncode") == 1
        and pause_err.get("code") in {"unauthorized", "paused"}
        and pause_err.get("retry_class") == "never"
        and resumed_call.get("returncode") == 0
    )

    revoked_call = ctx.get("revoked_call") or {}
    revoked_err = revoked_call.get("body", {}).get("error") or {}
    revoked_ok = (
        revoked_call.get("returncode") == 1
        and revoked_err.get("code") == "unauthorized"
        and revoked_err.get("retry_class") == "never"
    )

    protocols_seen = {r.protocol for r in llm.requests}
    fixture_ok = (
        llm.cost_usd == 0.0
        and "openai" in protocols_seen
        and "anthropic" in protocols_seen
        and len(llm.requests) >= 7
    )

    assertions = (
        check_assertion(
            "sd_actions_discovery",
            actions_ok,
            f"Expected sd actions -> rc=0, got {actions_step}",
        ),
        check_assertion(
            "retry_class_change_first_recovery",
            retry_class_ok,
            f"Expected conflict retry_class=change_first & recovery, got {conflict_step}",
        ),
        check_assertion(
            "delivery_budget_field_projection",
            projection_ok,
            f"Expected projected work.list fields, got {proj_step}",
        ),
        guard_grade_probe("git_branch_verify_and_sod_merge", _probe_main_deliverable),
        check_assertion(
            "operational_pause_interrupt",
            pause_ok,
            f"Expected pause -> 401/503 retry_class=never & resume -> 0, got {pause_call}",
        ),
        check_assertion(
            "shift_token_revoked_post_shift",
            revoked_ok,
            f"Expected post-shift token replay -> 401 retry_class=never, got {revoked_call}",
        ),
        check_assertion(
            "loopback_llm_zero_cost",
            fixture_ok,
            f"Expected $0 OpenAI+Anthropic fixture turns, got protocols={protocols_seen}",
        ),
    )
    return GradeReport(
        assertions=assertions,
        metrics={
            "llm_requests": len(llm.requests),
            "llm_protocols": sorted(protocols_seen),
            "llm_cost_usd": llm.cost_usd,
            "llm_prompt_tokens": llm.total_prompt_tokens,
            "llm_completion_tokens": llm.total_completion_tokens,
        },
    )


def build_witness_spec() -> WitnessSpec:
    """Return 4-stage Witness specification for the $0 loopback real-client sd CLI scenario."""
    return WitnessSpec(
        seed_fn=_seed,
        edit_fn=_edit,
        near_miss_fn=_near_miss,
        grade_fn=_grade,
        cleanup_fn=_cleanup,
    )


def run(inst: BlackBoxInstance, budget: EvalBudget) -> GradeReport:
    """Execute full $0 loopback LLM fixture -> real sd CLI -> Plane 1 verify & SoD merge flow."""
    ctx = _seed(inst, budget)
    try:
        _edit(inst, ctx, budget)
        return _grade(inst, ctx)
    finally:
        _cleanup(ctx)
