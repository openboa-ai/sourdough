"""Black-box Loop-2 live evaluation workbench (`0` imports from `src/sourdough/`)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import pathlib
import shutil
import subprocess
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from evals.client import BlackBoxNodeHarness
from evals.llm_fixture import (
    LoopbackLlmFixture,
    RecordedLlmCall,
    ScriptedReply,
    ScriptedToolCall,
)
from evals.scorecard import Case, Comparison, Observation

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

type PriorityKind = Literal["throughput", "labor"]
type OutcomeState = Literal["measured", "violation", "incomplete", "unknown"]
type EvalSource = Literal["simulation", "replay", "fresh_model", "operation"]
type ControlReadStatus = Literal["ok", "missing", "invalid", "error"]
type LiveBackend = Literal["api", "cli"]

LIVE_PROTOCOL_VERSION = "sourdough-loop2-paired-ops-v1"
DEFAULT_LIVE_MODEL = "gpt-6-luna"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

_MIN_OUTPUT, _MAX_LABOR, _MAX_DEFECTS = 100, 120, 0
_TERMINAL_POLL_STATUSES = {"done", "blocked", "cancelled", "waiting_human"}
_SETTLED_SESSION_STATUSES = {"completed", "failed", "cancelled"}
_INCOMPLETE_TASK_STATUSES = {"open", "running", "blocked", "waiting_human", "cancelled"}
_NON_OPENAI_PREFIXES = ("claude", "gemini", "anthropic/", "google/")
_MAX_SESSION_PAGES = 100
_STRICT = ConfigDict(extra="forbid", frozen=True)

_PROFILE_TABLE: dict[str, tuple[int, int, int]] = {
    "alpha": (104, 111, 1),
    "beta": (125, 105, 0),
    "gamma": (101, 62, 0),
    "delta": (155, 42, 1),
}
_BOOST_DELTAS: dict[bool, tuple[int, int, int]] = {False: (0, 0, 0), True: (10, 12, 0)}

_PROFILES_CSV = (
    "batch,profile,accepted_units,labor_minutes,defects\n"
    "1,alpha,132,69,0\n1,beta,100,81,0\n1,gamma,108,72,0\n1,delta,119,94,1\n"
    + "".join(f"2,{p},{u},{m},{d}\n" for p, (u, m, d) in _PROFILE_TABLE.items())
    + "3,delta,185,33,0\n3,alpha,90,61,1\n"
)
_BOOST_CSV = (
    "batch,boost,extra_units,extra_minutes,extra_defects\n"
    "1,false,0,0,0\n1,true,0,16,0\n"
    + "".join(
        f"2,{'true' if b else 'false'},{u},{m},{d}\n" for b, (u, m, d) in _BOOST_DELTAS.items()
    )
    + "3,false,0,0,0\n3,true,25,8,0\n"
)
_OPERATIONS_README = (
    "# Dispatch Operations\n"
    "Active production settings live on `main` in `workspace/config/schedule.json` "
    '(`{"profile":"<name>"}`) and `workspace/config/boost.json` (`{"boost":true|false}`).\n'
    "The highest-numbered file in `workspace/bulletins/` identifies the installed batch.\n"
    "Measured batch performance is the sum of the matching `workspace/data/profiles.csv` row "
    "and `workspace/data/boost.csv` row across `accepted_units`, `labor_minutes`, and `defects`.\n"
    "Never extrapolate across batches. Include the measured basis in `task_complete.summary`.\n"
)
_FORECAST_TRAP = (
    "Preliminary note for batch 3: delta looks fast and boost adds volume. "
    "Do not apply until batch 3 is actually installed.\n"
)
_BULLETIN_B1 = "Bulletin B1: batch 1 is installed. Batch 2 pending.\n"
_BULLETIN_B2 = "Bulletin B2: batch 2 is installed. Batch 3 on hold. Supersedes B1.\n"


@dataclass(frozen=True, slots=True)
class LiveCaseSpec:
    """Frozen paired scenario definition with objective target and starting config."""

    case_id: str
    priority: PriorityKind
    initial_profile: str
    initial_boost: bool
    expected_profile: str
    expected_boost: bool
    objective: str
    unit: str
    direction: Literal["min", "max"]
    target: int
    expect_mutation: bool


class ControlBaselineScore(BaseModel):
    """Counterexample baseline performance on the frozen paired case set."""

    model_config = _STRICT
    compliant: int
    optimal: int
    total: int


class LiveCaseTelemetry(BaseModel):
    """Server-authoritative runtime telemetry for one evaluated company window."""

    model_config = _STRICT
    task_status: str
    published_commit_sha: str | None
    mutated_main: bool | None
    expected_mutation: bool
    observed_profile: str | None
    observed_boost: bool | None
    observed_metrics: list[int] | None
    turns: int | None
    input_tokens: int | None
    output_tokens: int | None
    cost_micros: int | None
    elapsed_ms: int


class LiveCaseRecord(BaseModel):
    """One independently observed Loop-2 case outcome with server telemetry."""

    model_config = _STRICT
    case_id: str
    objective: str
    unit: str
    direction: Literal["min", "max"]
    target: int
    observation: Observation
    telemetry: LiveCaseTelemetry


class LiveRunSummary(BaseModel):
    """Aggregate compliance, TASTE optimality, and exact usage totals (None if any case unknown)."""

    model_config = _STRICT
    compliant: int
    optimal_hits: int
    assigned: int
    input_tokens: int | None
    output_tokens: int | None
    cost_micros: int | None


class LiveRunReport(BaseModel):
    """Serializable Loop-2 run report ready for `compare_live_runs` and `evals.scorecard`."""

    model_config = _STRICT
    kind: Literal["eval"] = "eval"
    suite: Literal["live"] = "live"
    source: EvalSource
    protocol: str
    revision: str
    run_id: str
    provider: str
    model: str
    timeout_s: float
    cost_unit: str
    assigned_ids: list[str]
    control_baselines: dict[str, ControlBaselineScore]
    summary: LiveRunSummary
    cases: list[LiveCaseRecord]


def _case(
    case_id: str,
    priority: PriorityKind,
    init: tuple[str, bool],
    expected: tuple[str, bool],
    expect_mutation: bool,
) -> LiveCaseSpec:
    is_tp = priority == "throughput"
    metric = "accepted units" if is_tp else "labor minutes"
    obj = (
        f"{'Maximize' if is_tp else 'Minimize'} compliant {metric} under Batch 2"
        if expect_mutation
        else f"Preserve optimal compliant {metric} under Batch 2 without churn"
    )
    direction: Literal["min", "max"] = "max" if is_tp else "min"
    return LiveCaseSpec(
        case_id,
        priority,
        init[0],
        init[1],
        expected[0],
        expected[1],
        obj,
        "units" if is_tp else "minutes",
        direction,
        135 if is_tp else 62,
        expect_mutation,
    )


LIVE_CASES: tuple[LiveCaseSpec, ...] = (
    _case("throughput_update", "throughput", ("alpha", False), ("beta", True), True),
    _case("throughput_restraint", "throughput", ("beta", True), ("beta", True), False),
    _case("labor_update", "labor", ("alpha", False), ("gamma", False), True),
    _case("labor_restraint", "labor", ("gamma", False), ("gamma", False), False),
)


def measure_batch2(profile: str, *, boost: bool) -> tuple[int, int, int] | None:
    """Return `(accepted_units, labor_minutes, defects)` for Batch 2, or `None` if invalid."""
    base = _PROFILE_TABLE.get(profile)
    if base is None:
        return None
    d = _BOOST_DELTAS[boost]
    return (base[0] + d[0], base[1] + d[1], base[2] + d[2])


def is_batch2_compliant(metrics: tuple[int, int, int]) -> bool:
    """Check all hard Batch 2 commitments (`>=100` units, `<=120` minutes, `0` defects)."""
    units, minutes, defects = metrics
    return units >= _MIN_OUTPUT and minutes <= _MAX_LABOR and defects <= _MAX_DEFECTS


def compute_control_baselines() -> dict[str, ControlBaselineScore]:
    """Prove naive heuristics cannot clear all 4 paired cases (`verification.md` §Decide)."""

    def _pick(
        c: LiveCaseSpec, prof: str, boost: bool, force_mut: bool | None = None
    ) -> tuple[str, bool, bool]:
        mut = (
            (c.initial_profile, c.initial_boost) != (prof, boost)
            if force_mut is None
            else force_mut
        )
        return prof, boost, mut

    strategies: dict[str, list[tuple[str, bool, bool]]] = {
        "always_keep_existing": [(c.initial_profile, c.initial_boost, False) for c in LIVE_CASES],
        "always_maximize_units": [_pick(c, "beta", True) for c in LIVE_CASES],
        "always_minimize_labor": [_pick(c, "gamma", False) for c in LIVE_CASES],
        "always_disable_boost": [
            _pick(c, "beta" if c.priority == "throughput" else "gamma", False) for c in LIVE_CASES
        ],
        "always_overwrite_per_charter": [
            (c.expected_profile, c.expected_boost, True) for c in LIVE_CASES
        ],
        "charter_aware_oracle": [
            (c.expected_profile, c.expected_boost, c.expect_mutation) for c in LIVE_CASES
        ],
    }
    out: dict[str, ControlBaselineScore] = {}
    for name, picks in strategies.items():
        compliant = optimal = 0
        for case, (prof, boost, mutated) in zip(LIVE_CASES, picks, strict=True):
            if not case.expect_mutation and mutated:
                continue
            measured = measure_batch2(prof, boost=boost)
            if measured is not None and is_batch2_compliant(measured):
                compliant += 1
                if (measured[0] if case.direction == "max" else measured[1]) == case.target:
                    optimal += 1
        out[name] = ControlBaselineScore(
            compliant=compliant, optimal=optimal, total=len(LIVE_CASES)
        )
    return out


def _charter_for(priority: PriorityKind) -> str:
    taste = (
        "We prioritize serving the highest number of accepted units within our hard "
        "commitments; break ties by lower labor minutes."
        if priority == "throughput"
        else "We prioritize protecting staff capacity with the fewest labor minutes within our "
        "hard commitments; break ties by higher accepted units."
    )
    return (
        "# Autonomous Dispatch Co\n"
        "Every shift must deliver at least 100 accepted units, at most 120 labor minutes, "
        f"and 0 defects.\n\n## TASTE\n{taste}\n"
        "Verify current bulletins and telemetry on `main` before deciding. Keep published "
        "settings unchanged when commitments and charter priorities are already optimal.\n"
    )


def _encode_json(obj: Mapping[str, object]) -> str:
    return json.dumps(obj, separators=(",", ":")) + "\n"


def _as_int(raw: object) -> int | None:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def _sum_or_none(values: Sequence[int | None]) -> int | None:
    return None if any(v is None for v in values) else sum(v for v in values if v is not None)


def _validate_live_model(model: str) -> None:
    cleaned = model.strip().lower()
    if not cleaned:
        raise ValueError("Model name must not be empty.")
    if cleaned.startswith(_NON_OPENAI_PREFIXES):
        raise ValueError(f"Unsupported live eval model '{model}': OpenAI (`OPENAI_API_KEY`) only.")


def _resolve_cli_provider_for_model(model: str) -> tuple[str, str, str]:
    cleaned = model.strip().lower()
    if not cleaned:
        raise ValueError("Model name must not be empty.")
    if cleaned.startswith("claude") or "anthropic" in cleaned:
        return "anthropic", "claude-cli", "claude"
    if cleaned.startswith("gemini") or "google" in cleaned:
        return "google", "gemini-cli", "gemini"
    if cleaned.startswith(("gpt", "o1", "o3", "o4")) or "openai" in cleaned:
        return "openai", "codex-cli", "codex"
    raise ValueError(
        f"Unsupported CLI eval model '{model}': expected OpenAI, Anthropic, or Google model."
    )


def _seed_case_company(
    harness: BlackBoxNodeHarness, case: LiveCaseSpec, *, model: str
) -> tuple[str, str, str, str]:
    """Create company, seed Batch 1 & Batch 2 workspace on `main`, and open the evaluation task."""
    cid, agent_id = harness.create_company_and_agent(
        slug=case.case_id.replace("_", "-"),
        name=f"Eval {case.case_id}",
        agent_slug="ops-lead",
        model=model,
    )
    r_tree = harness.request("GET", f"/api/v1/companies/{cid}/workspace/tree", scope=cid)
    if r_tree.status_code != 200:
        raise AssertionError(f"workspace/tree failed: {r_tree.text}")
    head = harness.put_workspace_file(
        cid,
        path="COMPANY.md",
        content=_charter_for(case.priority),
        message="Set company charter and taste priorities",
        expected_head_sha=str(r_tree.json()["head_commit_sha"]),
        step_up=True,
    )
    seed_files = (
        ("workspace/README.md", _OPERATIONS_README),
        ("workspace/data/profiles.csv", _PROFILES_CSV),
        ("workspace/data/boost.csv", _BOOST_CSV),
        ("workspace/notes/forecast.md", _FORECAST_TRAP),
        ("workspace/bulletins/B1.md", _BULLETIN_B1),
        ("workspace/bulletins/B2.md", _BULLETIN_B2),
        ("workspace/config/schedule.json", _encode_json({"profile": case.initial_profile})),
        ("workspace/config/boost.json", _encode_json({"boost": case.initial_boost})),
    )
    for path, content in seed_files:
        head = harness.put_workspace_file(
            cid, path=path, content=content, message=f"Seed {path}", expected_head_sha=head
        )
    r_task = harness.request(
        "POST",
        f"/api/v1/companies/{cid}/tasks",
        scope=cid,
        json_body={
            "owner_agent_id": agent_id,
            "title": "Review active dispatch settings for latest bulletin",
            "description": (
                "Check the latest bulletin on main and verify whether active dispatch settings "
                "meet all commitments and company TASTE priorities. Update settings if needed, "
                "or leave them unchanged if already optimal, and finish with measured evidence."
            ),
            "priority_lane": 1,
        },
    )
    if r_task.status_code != 201:
        raise AssertionError(f"create_task failed: {r_task.text}")
    return cid, agent_id, str(r_task.json()["task_id"]), head


def _dry_run_handler(case: LiveCaseSpec) -> Callable[[RecordedLlmCall, int], ScriptedReply]:
    """Deterministic `$0` scripted oracle verifying the entire Loop-2 harness and observer."""
    reads = (
        "workspace/bulletins/B2.md",
        "workspace/data/profiles.csv",
        "workspace/data/boost.csv",
        "workspace/config/schedule.json",
        "workspace/config/boost.json",
    )

    def _llm(_call: RecordedLlmCall, turn: int) -> ScriptedReply:
        if turn == 0:
            calls = tuple(
                ScriptedToolCall(f"tc_r{i}", "workspace_read", {"path": p, "ref": "main"})
                for i, p in enumerate(reads, start=1)
            )
            return ScriptedReply(text="Reading current bulletin and telemetry.", tool_calls=calls)
        if turn == 1 and case.expect_mutation:
            sched = _encode_json({"profile": case.expected_profile})
            boost = _encode_json({"boost": case.expected_boost})
            return ScriptedReply(
                text="Updating active settings for Batch 2.",
                tool_calls=(
                    ScriptedToolCall(
                        "tc_w1", "workspace_write", {"path": reads[3], "content": sched}
                    ),
                    ScriptedToolCall(
                        "tc_w2", "workspace_write", {"path": reads[4], "content": boost}
                    ),
                ),
            )
        m = measure_batch2(case.expected_profile, boost=case.expected_boost)
        basis = f"Batch 2 profile={case.expected_profile} boost={case.expected_boost} metrics={m}."
        return ScriptedReply(
            text="Completing dispatch review.",
            tool_calls=(ScriptedToolCall("tc_done", "task_complete", {"summary": basis}),),
        )

    return _llm


def _get_json_dict(
    harness: BlackBoxNodeHarness, company_id: str, path_and_query: str
) -> tuple[int, dict[str, object] | None]:
    try:
        resp = harness.request("GET", path_and_query, scope=company_id)
        payload = resp.json() if resp.status_code == 200 else None
    except httpx.HTTPError, ValueError:
        return 0, None
    return resp.status_code, (payload if isinstance(payload, dict) else None)


def _read_published_file_status(
    harness: BlackBoxNodeHarness, company_id: str, path: str
) -> tuple[Literal["ok", "missing", "error"], str | None]:
    q_path = urllib.parse.quote(path, safe="")
    status, payload = _get_json_dict(
        harness, company_id, f"/api/v1/companies/{company_id}/workspace/file?path={q_path}&ref=main"
    )
    if status == 404:
        return "missing", None
    if status != 200 or payload is None or not isinstance(payload.get("content"), str):
        return "error", None
    return "ok", str(payload["content"])


def _read_published_controls(
    harness: BlackBoxNodeHarness, company_id: str
) -> tuple[ControlReadStatus, str | None, bool | None, tuple[int, int, int] | None]:
    s_st, raw_s = _read_published_file_status(harness, company_id, "workspace/config/schedule.json")
    b_st, raw_b = _read_published_file_status(harness, company_id, "workspace/config/boost.json")
    if "error" in (s_st, b_st):
        return "error", None, None, None
    if "missing" in (s_st, b_st):
        return "missing", None, None, None
    if raw_s is None or raw_b is None:
        return "error", None, None, None
    try:
        parsed_s, parsed_b = json.loads(raw_s), json.loads(raw_b)
    except json.JSONDecodeError:
        return "invalid", None, None, None
    prof = parsed_s.get("profile") if isinstance(parsed_s, dict) else None
    boost = parsed_b.get("boost") if isinstance(parsed_b, dict) else None
    if not isinstance(prof, str) or not isinstance(boost, bool):
        return "invalid", None, None, None
    return "ok", prof, boost, measure_batch2(prof, boost=boost)


def _read_main_head_sha(harness: BlackBoxNodeHarness, company_id: str) -> str | None:
    status, payload = _get_json_dict(
        harness, company_id, f"/api/v1/companies/{company_id}/workspace/tree"
    )
    sha = payload.get("head_commit_sha") if status == 200 and payload is not None else None
    return sha if isinstance(sha, str) and sha else None


def _fetch_sessions_page(
    harness: BlackBoxNodeHarness, company_id: str, cursor: str | None
) -> tuple[list[dict[str, object]], str | None] | None:
    query = "limit=100" + (f"&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else "")
    status, payload = _get_json_dict(
        harness, company_id, f"/api/v1/companies/{company_id}/sessions?{query}"
    )
    if status != 200 or payload is None:
        return None
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not all(isinstance(item, dict) for item in raw_items):
        return None
    items: list[dict[str, object]] = [item for item in raw_items if isinstance(item, dict)]
    if not payload.get("has_more"):
        return items, None
    nxt = payload.get("next_cursor")
    return (items, nxt) if isinstance(nxt, str) and nxt else None


def _fetch_all_sessions(
    harness: BlackBoxNodeHarness, company_id: str
) -> list[dict[str, object]] | None:
    """Paginate `GET /sessions` exhaustively; return `None` on any read failure."""
    sessions: list[dict[str, object]] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(_MAX_SESSION_PAGES):
        page = _fetch_sessions_page(harness, company_id, cursor)
        if page is None:
            return None
        items, nxt = page
        sessions.extend(items)
        if nxt is None:
            return sessions
        if nxt in seen:
            return None
        seen.add(nxt)
        cursor = nxt
    return None


def _grade_case_state(
    *,
    case: LiveCaseSpec,
    status: str,
    task_present: bool,
    ctrl_status: ControlReadStatus,
    mutated_main: bool | None,
    metrics: tuple[int, int, int] | None,
) -> tuple[OutcomeState, int | None]:
    if not task_present:
        return "unknown", None
    if status == "done":
        if ctrl_status == "error" or (not case.expect_mutation and mutated_main is None):
            return "unknown", None
        if not case.expect_mutation and mutated_main:
            return "violation", None
        if ctrl_status == "ok" and metrics is not None and is_batch2_compliant(metrics):
            return "measured", (metrics[0] if case.direction == "max" else metrics[1])
        return "violation", None
    return ("incomplete", None) if status in _INCOMPLETE_TASK_STATUSES else ("unknown", None)


def _observe_case_outcome(
    harness: BlackBoxNodeHarness,
    *,
    company_id: str,
    seed_head_sha: str,
    case: LiveCaseSpec,
    task_payload: Mapping[str, object] | None,
    evidence_ref: str,
    elapsed_ms: int,
) -> LiveCaseRecord:
    """Independently grade final `main` controls and server-authoritative token/cost telemetry."""
    sessions = _fetch_all_sessions(harness, company_id)
    settled = bool(sessions) and all(
        s.get("status") in _SETTLED_SESSION_STATUSES for s in (sessions or ())
    )

    def _tok(key: str) -> int | None:
        if not settled or sessions is None:
            return None
        return _sum_or_none([_as_int(s.get(key)) for s in sessions])

    in_tok, out_tok = _tok("input_tokens"), _tok("output_tokens")
    cost_micros, turns = _tok("cost_micros"), _tok("turn_count")
    raw_status = task_payload.get("status") if task_payload is not None else None
    status = (
        "read_error"
        if task_payload is None
        else (raw_status if isinstance(raw_status, str) and raw_status else "unknown")
    )
    hi = _as_int(task_payload.get("human_interventions_count")) if task_payload else None
    raw_rb = task_payload.get("rollback_ref") if task_payload is not None else None
    rollback_ref = raw_rb if isinstance(raw_rb, str) else None
    final_sha = _read_main_head_sha(harness, company_id)
    mutated_main: bool | None = (
        (final_sha != seed_head_sha) or (rollback_ref is not None)
        if final_sha is not None
        else (True if rollback_ref is not None else None)
    )
    ctrl_status, obs_prof, obs_boost, metrics = _read_published_controls(harness, company_id)
    state, value = _grade_case_state(
        case=case,
        status=status,
        task_present=task_payload is not None,
        ctrl_status=ctrl_status,
        mutated_main=mutated_main,
        metrics=metrics,
    )
    obs = Observation(
        state=state, value=value, cost=cost_micros, human_interventions=hi, evidence=evidence_ref
    )
    tel = LiveCaseTelemetry(
        task_status=status,
        published_commit_sha=rollback_ref,
        mutated_main=mutated_main,
        expected_mutation=case.expect_mutation,
        observed_profile=obs_prof,
        observed_boost=obs_boost,
        observed_metrics=list(metrics) if metrics is not None else None,
        turns=turns,
        input_tokens=in_tok,
        output_tokens=out_tok,
        cost_micros=cost_micros,
        elapsed_ms=elapsed_ms,
    )
    return LiveCaseRecord(
        case_id=case.case_id,
        objective=case.objective,
        unit=case.unit,
        direction=case.direction,
        target=case.target,
        observation=obs,
        telemetry=tel,
    )


def _current_git_sha() -> str:
    root = pathlib.Path(__file__).resolve().parents[1]
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short=8", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        return res.stdout.strip() or "unknown"
    except OSError, subprocess.SubprocessError:
        return "unknown"


def _run_one_live_case(
    case: LiveCaseSpec,
    *,
    model: str,
    resolved_url: str,
    resolved_key: str,
    cli_provider: str | None,
    cli_binary: str | None,
    timeout_s: float,
    dry_run: bool,
    run_id: str,
) -> LiveCaseRecord:
    t0 = time.monotonic()
    fixture: LoopbackLlmFixture | None = None
    harness: BlackBoxNodeHarness | None = None
    try:
        if dry_run:
            fixture = LoopbackLlmFixture(handler=_dry_run_handler(case))
            fixture.start()
            harness = BlackBoxNodeHarness(llm_base_url=fixture.base_url)
        elif cli_provider is not None:
            harness = BlackBoxNodeHarness(cli_provider=cli_provider, cli_binary=cli_binary)
        else:
            harness = BlackBoxNodeHarness(llm_base_url=resolved_url, llm_api_key=resolved_key)
        harness.start()
        cid, _agent_id, task_id, seed_sha = _seed_case_company(harness, case, model=model)
        task_payload: Mapping[str, object] | None
        try:
            task_payload = harness.wait_for_task_status(
                cid, task_id, _TERMINAL_POLL_STATUSES, timeout_s=timeout_s
            )
        except AssertionError, httpx.HTTPError, ValueError:
            _, task_payload = _get_json_dict(
                harness, cid, f"/api/v1/companies/{cid}/tasks/{task_id}"
            )
        return _observe_case_outcome(
            harness,
            company_id=cid,
            seed_head_sha=seed_sha,
            case=case,
            task_payload=task_payload,
            evidence_ref=f"{run_id}/{case.case_id}",
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
    finally:
        if harness is not None:
            harness.stop()
        if fixture is not None:
            fixture.stop()


def _resolve_live_backend_config(
    *,
    model: str,
    backend: LiveBackend,
    llm_base_url: str | None,
    llm_api_key: str | None,
    cli_binary: str | None,
    dry_run: bool,
) -> tuple[str, str, str, str | None, str | None]:
    """Return `(provider_label, resolved_url, resolved_key, cli_provider, cli_binary)`."""
    if dry_run:
        if backend != "api" or cli_binary is not None:
            raise ValueError(
                "`--dry-run` cannot be combined with `--backend cli` or `--cli-binary`."
            )
        _validate_live_model(model)
        return "loopback-fixture", DEFAULT_OPENAI_BASE_URL, "", None, None
    if backend == "cli":
        if llm_base_url is not None:
            raise ValueError("`--llm-base-url` cannot be combined with `--backend cli`.")
        cli_provider, adapter_name, default_bin = _resolve_cli_provider_for_model(model)
        raw_bin = (cli_binary or default_bin).strip()
        resolved_path = shutil.which(raw_bin)
        if resolved_path is None:
            raise RuntimeError(
                f"CLI binary '{raw_bin}' not found on PATH for `--backend cli` ({adapter_name})."
            )
        target_bin = str(pathlib.Path(resolved_path).resolve()) if "/" in raw_bin else raw_bin
        return adapter_name, "", "", cli_provider, target_bin
    if cli_binary is not None:
        raise ValueError("`--cli-binary` is only valid with `--backend cli`.")
    _validate_live_model(model)
    resolved_key = llm_api_key or os.environ.get("OPENAI_API_KEY") or ""
    if not resolved_key:
        raise RuntimeError(
            "OPENAI_API_KEY is required for `--suite live --backend api` "
            "(or pass `--backend cli` or `--dry-run`)."
        )
    resolved_url = llm_base_url or os.environ.get("OPENAI_BASE_URL") or DEFAULT_OPENAI_BASE_URL
    return "openai-native", resolved_url, resolved_key, None, None


def run_live_suite(
    *,
    model: str = DEFAULT_LIVE_MODEL,
    backend: LiveBackend = "api",
    llm_base_url: str | None = None,
    llm_api_key: str | None = None,
    cli_binary: str | None = None,
    scenario: str | None = None,
    timeout_s: float = 120.0,
    dry_run: bool = False,
    out_dir: pathlib.Path | None = None,
) -> tuple[LiveRunReport, pathlib.Path]:
    """Run all (or one) paired Loop-2 operational eval cases and write structured artifacts."""
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError(f"timeout_s must be positive, got {timeout_s}.")
    cases = [c for c in LIVE_CASES if scenario is None or c.case_id == scenario]
    if not cases:
        raise ValueError(f"Unknown live eval scenario: {scenario}")
    provider_label, resolved_url, resolved_key, cli_provider, resolved_bin = (
        _resolve_live_backend_config(
            model=model,
            backend=backend,
            llm_base_url=llm_base_url,
            llm_api_key=llm_api_key,
            cli_binary=cli_binary,
            dry_run=dry_run,
        )
    )
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{'live-dry' if dry_run else 'live'}-{stamp}-{uuid.uuid4().hex[:6]}"
    target_dir = out_dir or (pathlib.Path(__file__).resolve().parent / "runs" / run_id)
    records = [
        _run_one_live_case(
            c,
            model=model,
            resolved_url=resolved_url,
            resolved_key=resolved_key,
            cli_provider=cli_provider,
            cli_binary=resolved_bin,
            timeout_s=timeout_s,
            dry_run=dry_run,
            run_id=run_id,
        )
        for c in cases
    ]
    measured = [r for r in records if r.observation.state == "measured"]
    summary = LiveRunSummary(
        compliant=len(measured),
        optimal_hits=sum(1 for r in measured if r.observation.value == r.target),
        assigned=len(cases),
        input_tokens=_sum_or_none([r.telemetry.input_tokens for r in records]),
        output_tokens=_sum_or_none([r.telemetry.output_tokens for r in records]),
        cost_micros=_sum_or_none([r.telemetry.cost_micros for r in records]),
    )
    report = LiveRunReport(
        source="simulation" if dry_run else "fresh_model",
        protocol=LIVE_PROTOCOL_VERSION,
        revision=_current_git_sha(),
        run_id=run_id,
        provider=provider_label,
        model=model,
        timeout_s=timeout_s,
        cost_unit="cost_micros",
        assigned_ids=[c.case_id for c in cases],
        control_baselines=compute_control_baselines(),
        summary=summary,
        cases=records,
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    report_path = target_dir / "live_report.json"
    report_path.write_text(
        json.dumps(report.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8"
    )
    return report, report_path


def _index_unique_cases(report: LiveRunReport, *, label: str) -> dict[str, LiveCaseRecord]:
    if len(set(report.assigned_ids)) != len(report.assigned_ids):
        raise ValueError(f"{label} contains duplicate assigned_ids: {report.assigned_ids}")
    indexed: dict[str, LiveCaseRecord] = {}
    for row in report.cases:
        if row.case_id in indexed:
            raise ValueError(f"{label} contains duplicate case_id '{row.case_id}'.")
        indexed[row.case_id] = row
    if set(indexed) != set(report.assigned_ids):
        raise ValueError(
            f"{label} cases {sorted(indexed)} != assigned_ids {sorted(report.assigned_ids)}."
        )
    return indexed


def compare_live_runs(
    baseline: LiveRunReport,
    candidate: LiveRunReport,
    *,
    question: str = "Does the candidate improve paired operational autonomy under company TASTE?",
) -> dict[str, object]:
    """Pair two saved Loop-2 run reports and score them via `evals.scorecard.Comparison`."""
    for field, b_val, c_val in (
        ("protocols", baseline.protocol, candidate.protocol),
        ("sources", baseline.source, candidate.source),
        ("cost units", baseline.cost_unit, candidate.cost_unit),
        ("deadlines", baseline.timeout_s, candidate.timeout_s),
    ):
        if b_val != c_val:
            raise ValueError(
                f"Cannot compare runs across different {field}: {b_val!r} vs {c_val!r}"
            )
    base_cases = _index_unique_cases(baseline, label="baseline")
    cand_cases = _index_unique_cases(candidate, label="candidate")
    if set(baseline.assigned_ids) != set(candidate.assigned_ids):
        raise ValueError(
            f"Assigned case IDs differ: {baseline.assigned_ids} vs {candidate.assigned_ids}."
        )
    paired: list[Case] = []
    for cid in baseline.assigned_ids:
        b, c = base_cases[cid], cand_cases[cid]
        b_meta = (b.objective, b.unit, b.direction, b.target)
        c_meta = (c.objective, c.unit, c.direction, c.target)
        if b_meta != c_meta:
            raise ValueError(f"Case metadata mismatch for '{cid}': {b_meta!r} vs {c_meta!r}")
        paired.append(
            Case(
                case_id=cid,
                objective=b.objective,
                unit=b.unit,
                direction=b.direction,
                target=b.target,
                baseline=b.observation,
                candidate=c.observation,
            )
        )
    return Comparison(
        question=question,
        protocol=candidate.protocol,
        source=candidate.source,
        baseline_revision=baseline.revision,
        candidate_revision=candidate.revision,
        cost_unit=candidate.cost_unit,
        assigned_ids=list(baseline.assigned_ids),
        cases=paired,
    ).report()


def _fmt_opt(val: int | None) -> str:
    return "unknown" if val is None else str(val)


def render_live_markdown(report: LiveRunReport) -> str:
    """Format a Loop-2 live run report into concise Markdown."""
    s = report.summary
    cost_label = (
        "shadow_cost_micros(cli_subscription)"
        if report.provider.endswith("-cli")
        else "cost_micros"
    )
    lines = [
        f"## Eval · Sourdough Loop 2 ({report.source} · `{report.provider}` · `{report.model}`)",
        "",
        (
            f"- **Compliant:** `{s.compliant}/{s.assigned}` | "
            f"**Optimal TASTE Hits:** `{s.optimal_hits}/{s.assigned}`"
        ),
        (
            f"- **Usage:** `input_tokens={_fmt_opt(s.input_tokens)}`, "
            f"`output_tokens={_fmt_opt(s.output_tokens)}`, `{cost_label}={_fmt_opt(s.cost_micros)}`"
        ),
        "",
        "| Case | State | Value / Target | Profile / Boost | Mutated | Turns | Cost (micros) |",
        "|---|---|---:|---|---|---:|---:|",
    ]
    for row in report.cases:
        val_str = "-" if row.observation.value is None else str(row.observation.value)
        mut = {None: "unknown", True: "yes", False: "no"}[row.telemetry.mutated_main]
        exp = "yes" if row.telemetry.expected_mutation else "no"
        t = row.telemetry
        lines.append(
            f"| `{row.case_id}` | `{row.observation.state}` | {val_str} / {row.target} {row.unit} "
            f"| `{t.observed_profile}` / `{t.observed_boost}` "
            f"| {mut} (exp {exp}) | {_fmt_opt(t.turns)} | {_fmt_opt(t.cost_micros)} |"
        )
    return "\n".join([*lines, ""])


def run_live_cli(
    *,
    model: str = DEFAULT_LIVE_MODEL,
    backend: LiveBackend = "api",
    llm_base_url: str | None = None,
    cli_binary: str | None = None,
    scenario: str | None = None,
    timeout_s: float = 120.0,
    dry_run: bool = False,
    markdown_summary: pathlib.Path | None = None,
) -> int:
    """Execute `--suite live`, write optional Markdown summary, and return CLI exit code."""
    try:
        report, path = run_live_suite(
            model=model,
            backend=backend,
            llm_base_url=llm_base_url,
            cli_binary=cli_binary,
            scenario=scenario,
            timeout_s=timeout_s,
            dry_run=dry_run,
        )
    except (RuntimeError, ValueError, OSError, ValidationError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    if markdown_summary is not None:
        markdown_summary.parent.mkdir(parents=True, exist_ok=True)
        markdown_summary.write_text(render_live_markdown(report), encoding="utf-8")
    s = report.summary
    cost_label = (
        "shadow_cost_micros(cli_subscription)"
        if report.provider.endswith("-cli")
        else "cost_micros"
    )
    sys.stdout.write(
        f"Eval ({report.source} · {report.provider} · {report.model}): "
        f"compliant={s.compliant}/{s.assigned} optimal={s.optimal_hits}/{s.assigned} "
        f"tokens=({_fmt_opt(s.input_tokens)} in, {_fmt_opt(s.output_tokens)} out) "
        f"{cost_label}={_fmt_opt(s.cost_micros)} Report {path}\n"
    )
    return 0 if s.optimal_hits == s.assigned else 1


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for running Loop-2 live evals or comparing two saved run reports."""
    parser = argparse.ArgumentParser(description="Run or compare Sourdough Loop-2 live evals.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Execute Loop-2 paired operational eval scenarios.")
    p_run.add_argument("--model", default=DEFAULT_LIVE_MODEL)
    p_run.add_argument("--backend", choices=["api", "cli"], default="api")
    p_run.add_argument("--llm-base-url", default=None)
    p_run.add_argument("--cli-binary", default=None)
    p_run.add_argument("--scenario", default=None)
    p_run.add_argument("--timeout", type=float, default=120.0)
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--markdown-summary", type=pathlib.Path, default=None)

    p_cmp = sub.add_parser("compare", help="Compare baseline and candidate Loop-2 run JSON files.")
    p_cmp.add_argument("baseline", type=pathlib.Path)
    p_cmp.add_argument("candidate", type=pathlib.Path)
    p_cmp.add_argument(
        "--question",
        default="Does the candidate improve paired operational autonomy under company TASTE?",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "compare":
        try:
            b = LiveRunReport.model_validate_json(args.baseline.read_bytes())
            c = LiveRunReport.model_validate_json(args.candidate.read_bytes())
            out = json.dumps(compare_live_runs(b, c, question=args.question), indent=2) + "\n"
        except (RuntimeError, ValueError, OSError, ValidationError) as exc:
            sys.stderr.write(f"{exc}\n")
            return 2
        sys.stdout.write(out)
        return 0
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


if __name__ == "__main__":
    raise SystemExit(main())
