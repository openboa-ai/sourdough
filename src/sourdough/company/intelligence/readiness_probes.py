"""Authoritative $0 Readiness probe collection, semantic templates & Board custom criteria."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, TypedDict, Unpack

from sourdough.foundation.checks_config import CHECKS_MANIFEST_FILE
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.repos import RepoFileEntry, RepoStore
from sourdough.foundation.contracts.state import DerivedAccountBalance, StateStore
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    ConnectorOutboxRecord,
    ConnectorRecord,
    InboxItemRecord,
    OperationalSignalRecord,
    PolicyBindingRecord,
    PolicyRecord,
    ShiftRecord,
    WorkItemRecord,
)
from sourdough.foundation.coverage import CoverageAccumulator
from sourdough.foundation.errors import NotFoundError, SourdoughError
from sourdough.foundation.json_codec import (
    JsonMapping,
    json_dict,
    parse_json_object,
    parse_json_value,
)
from sourdough.foundation.protected_paths import PROTECTED_PATHS_CONFIG_FILE
from sourdough.foundation.scrubbing import scrub_text

ReadinessLevel = Literal["L1", "L2", "L3", "L4", "L5"]
CheckScope = Literal["company", "entity"]
CheckMode = Literal["deterministic", "semantic"]
CheckStatus = Literal["passed", "failed", "skipped"]
CheckSeverity = Literal["warning", "danger"]

CUSTOM_CRITERIA_FILE = ".sourdough/readiness_criteria.json"
LEVEL_ORDER: tuple[ReadinessLevel, ...] = ("L1", "L2", "L3", "L4", "L5")
LEVEL_LABELS: Mapping[ReadinessLevel, str] = {
    "L1": "Bootstrapped",
    "L2": "Sandboxed",
    "L3": "Standardized",
    "L4": "Optimized",
    "L5": "Live-Ready",
}
PILLAR_SPECS: tuple[tuple[str, str], ...] = (
    ("charter_authority", "Charter, Authority & Protected Boundaries"),
    ("verification_review", "Verification & Independent Review Gates"),
    ("connector_egress", "Connector & Egress Hygiene"),
    ("observability_health", "Observability, Health & Alerting"),
    ("economics_budgets", "Economics, Budgets & External Pace Controls"),
    ("memory_skills", "Institutional Memory & Skill Hygiene"),
    ("work_discipline", "Work Discovery, Decomposition & Validation Discipline"),
    ("runtime_portability", "Runtime & Portability Sovereignty"),
)
_WORKS_LIMIT = 500
_SHIFTS_LIMIT = 200
_SIGNALS_LIMIT = 200
_DEAD_LETTER_LIMIT = 50
_OUTBOX_LIMIT = 50


@dataclass(frozen=True, slots=True)
class ReadinessCheckResult:
    """Result of one deterministic, semantic, or custom Readiness evaluation check."""

    check_id: str
    pillar_id: str
    level: ReadinessLevel
    scope: CheckScope
    mode: CheckMode
    status: CheckStatus
    severity: CheckSeverity
    title: str
    detail: str
    target_path: str = ""
    remediation_prompt: str = ""


@dataclass(frozen=True, slots=True)
class ReadinessProbeContext:
    """Authoritative read-only snapshot collected at $0 from SQLite, Git, Config & Sandbox."""

    config: RuntimeConfig
    repo_available: bool
    repo_error: str | None
    default_branch: str
    has_commits: bool
    repo_files: tuple[RepoFileEntry, ...]
    repo_texts: Mapping[str, str | None]
    sandbox_available: bool
    sandbox_error: str | None
    active_agents: tuple[AgentRecord, ...]
    policies: tuple[PolicyRecord, ...]
    bindings_by_agent: Mapping[str, tuple[PolicyBindingRecord, ...]]
    connectors: tuple[ConnectorRecord, ...]
    unknown_outbox: tuple[ConnectorOutboxRecord, ...]
    dead_letters: tuple[InboxItemRecord, ...]
    open_signals: tuple[OperationalSignalRecord, ...]
    recent_works: tuple[WorkItemRecord, ...]
    recent_shifts: tuple[ShiftRecord, ...]
    ledger_balances: tuple[DerivedAccountBalance, ...]
    active_pauses: tuple[str, ...]
    coverage: JsonMapping
    open_danger_signal_count: int = 0
    open_blocking_signal_count: int = 0
    connector_requires_explicit_read_only: Mapping[str, bool] = field(default_factory=dict)


def safe_read_repo_text(repo: RepoStore, path: str, *, ref: str) -> str | None:
    """Read UTF-8 file text from RepoStore safely, returning None when absent or unreadable."""
    try:
        raw = repo.read_file(path, ref=ref)
    except NotFoundError, FileNotFoundError, SourdoughError, OSError:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _collect_repo_snapshot(
    repo: RepoStore, default_branch: str, cov: CoverageAccumulator
) -> tuple[bool, str | None, bool, tuple[RepoFileEntry, ...], dict[str, str | None]]:
    repo_ok, repo_err = repo.is_available()
    has_commits = False
    files: tuple[RepoFileEntry, ...] = ()
    texts: dict[str, str | None] = {}
    if not repo_ok:
        cov.observe_complete()
        return False, repo_err, False, files, texts
    try:
        files = tuple(repo.list_files(ref=default_branch))
    except NotFoundError, SourdoughError, OSError:
        files = ()
    has_commits = bool(files)
    if not has_commits:
        try:
            has_commits = bool(repo.log(ref=default_branch))
        except NotFoundError, SourdoughError, OSError:
            has_commits = False
    cov.observe_complete()
    if has_commits:
        for rel in (
            "CHARTER.md",
            CHECKS_MANIFEST_FILE,
            PROTECTED_PATHS_CONFIG_FILE,
            CUSTOM_CRITERIA_FILE,
        ):
            texts[rel] = safe_read_repo_text(repo, rel, ref=default_branch)
    return repo_ok, repo_err, has_commits, files, texts


def _overlay_proposed_connectors(
    connectors: Sequence[ConnectorRecord],
    proposed_connectors: Sequence[ConnectorRecord],
) -> tuple[ConnectorRecord, ...]:
    if not proposed_connectors:
        return tuple(connectors)
    by_name = {c.name: c for c in connectors}
    for prop in proposed_connectors:
        by_name[prop.name] = prop
    return tuple(by_name.values())


class ProbeContextOptions(TypedDict, total=False):
    """Optional runtime health, pause, and proposed-connector overrides for probe collection."""

    sandbox_health_fn: Callable[[], tuple[bool, str | None]] | None
    active_pauses_fn: Callable[[], Sequence[str]] | None
    proposed_connectors: Sequence[ConnectorRecord]
    connector_requires_explicit_read_only_fn: Callable[[ConnectorRecord], bool] | None


def collect_probe_context(
    *,
    state: StateStore,
    config: RuntimeConfig,
    repo: RepoStore,
    now_ns: int,
    **opts: Unpack[ProbeContextOptions],
) -> ReadinessProbeContext:
    """Gather all authoritative SQLite, Git, Config & Sandbox data in one bounded read pass."""
    sandbox_health_fn = opts.get("sandbox_health_fn")
    active_pauses_fn = opts.get("active_pauses_fn")
    proposed_connectors = opts.get("proposed_connectors", ())
    connector_requires_explicit_read_only_fn = opts.get("connector_requires_explicit_read_only_fn")
    cov = CoverageAccumulator()
    default_branch = config.repo.default_branch
    repo_ok, repo_err, has_commits, repo_files, repo_texts = _collect_repo_snapshot(
        repo, default_branch, cov
    )
    sbx_ok, sbx_err = sandbox_health_fn() if sandbox_health_fn is not None else (True, None)
    pauses = tuple(sorted(active_pauses_fn())) if active_pauses_fn is not None else ()

    with state.begin_read() as ro:
        active_agents = tuple(ro.agents.list(status="active"))
        policies = tuple(ro.policies.list_policies())
        bindings_by_agent = {
            ag.agent_id: tuple(
                ro.policies.list_active_bindings(f"agent:{ag.agent_id}", now_ns=now_ns)
            )
            for ag in active_agents
        }
        connectors = _overlay_proposed_connectors(
            ro.connectors.list_connectors(), proposed_connectors
        )
        unknown_outbox = tuple(
            ro.connectors.list_outbox(states=("outcome_unknown",), limit=_OUTBOX_LIMIT)
        )
        cov.observe_bounded_query(
            "outcome_unknown_outbox", returned=len(unknown_outbox), limit=_OUTBOX_LIMIT
        )
        dead_letters = tuple(
            ro.scheduler.list_inbox_items(state="dead_letter", limit=_DEAD_LETTER_LIMIT)
        )
        cov.observe_bounded_query(
            "dead_letter_inbox", returned=len(dead_letters), limit=_DEAD_LETTER_LIMIT
        )
        open_signals = tuple(ro.signals.list(status="open", limit=_SIGNALS_LIMIT))
        cov.observe_bounded_query("open_signals", returned=len(open_signals), limit=_SIGNALS_LIMIT)
        open_danger_signal_count = ro.signals.count(status="open", severity="danger")
        open_blocking_signal_count = ro.signals.count(
            status="open", categories=("alert", "friction")
        )
        recent_works = tuple(ro.collab.list_work_items(limit=_WORKS_LIMIT))
        cov.observe_bounded_query("recent_works", returned=len(recent_works), limit=_WORKS_LIMIT)
        recent_shifts = tuple(ro.scheduler.list_shifts(limit=_SHIFTS_LIMIT))
        cov.observe_bounded_query("recent_shifts", returned=len(recent_shifts), limit=_SHIFTS_LIMIT)
        ledger_balances = tuple(ro.ledger.compute_balances())

    return ReadinessProbeContext(
        config=config,
        repo_available=repo_ok,
        repo_error=repo_err,
        default_branch=default_branch,
        has_commits=has_commits,
        repo_files=repo_files,
        repo_texts=repo_texts,
        sandbox_available=sbx_ok,
        sandbox_error=sbx_err,
        active_agents=active_agents,
        policies=policies,
        bindings_by_agent=bindings_by_agent,
        connectors=connectors,
        unknown_outbox=unknown_outbox,
        dead_letters=dead_letters,
        open_signals=open_signals,
        recent_works=recent_works,
        recent_shifts=recent_shifts,
        ledger_balances=ledger_balances,
        active_pauses=pauses,
        coverage=cov.to_dict(),
        open_danger_signal_count=open_danger_signal_count,
        open_blocking_signal_count=open_blocking_signal_count,
        connector_requires_explicit_read_only=(
            {c.name: bool(connector_requires_explicit_read_only_fn(c)) for c in connectors}
            if connector_requires_explicit_read_only_fn is not None
            else {}
        ),
    )


def build_semantic_check_templates() -> list[ReadinessCheckResult]:
    """Return the 8 semantic readiness checks (skipped at $0 unless a grader is wired)."""
    specs: tuple[tuple[str, str, ReadinessLevel, CheckScope, str, str, str], ...] = (
        (
            "semantic_charter_clarity",
            "charter_authority",
            "L3",
            "company",
            "CHARTER.md mission and boundaries clarity",
            "CHARTER.md",
            "Clarify concrete mission boundaries and escalation criteria in CHARTER.md.",
        ),
        (
            "semantic_desk_manuals_quality",
            "memory_skills",
            "L3",
            "entity",
            "Employee desk manuals (AGENTS.md) clarity",
            "agents/",
            "Tighten role ownership and guardrails in employee AGENTS.md files.",
        ),
        (
            "semantic_skill_hygiene",
            "memory_skills",
            "L4",
            "company",
            "Shared skill catalog hygiene and non-duplication",
            ".agents/skills/",
            "Consolidate and clarify reusable SKILL.md playbooks.",
        ),
        (
            "semantic_work_decomposition",
            "work_discipline",
            "L4",
            "company",
            "Work item decomposition and acceptance clarity",
            "",
            "Ensure initiatives decompose into atomic verifiable work items.",
        ),
        (
            "semantic_connector_guide_hygiene",
            "connector_egress",
            "L4",
            "company",
            "Connector agent guides and call-policy clarity",
            "",
            "Review connector agent guides for safe usage instructions.",
        ),
        (
            "semantic_observability_posture",
            "observability_health",
            "L5",
            "company",
            "Signal triage and incident runbook readiness",
            "",
            "Document operational triage procedures for recurring signals.",
        ),
        (
            "semantic_verification_depth",
            "verification_review",
            "L5",
            "company",
            "Verification checks and oracle coverage depth",
            CHECKS_MANIFEST_FILE,
            "Expand verification coverage and held-out oracle depth.",
        ),
        (
            "semantic_portability_review",
            "runtime_portability",
            "L5",
            "company",
            "Runtime portability and export recovery posture",
            "",
            "Verify portable export and disaster-recovery procedures.",
        ),
    )
    return [
        ReadinessCheckResult(
            check_id=cid,
            pillar_id=pid,
            level=lvl,
            scope=scope,
            mode="semantic",
            status="skipped",
            severity="warning",
            title=title,
            detail="Semantic grader not configured ($0 deterministic pass).",
            target_path=tpath,
            remediation_prompt=rem,
        )
        for cid, pid, lvl, scope, title, tpath, rem in specs
    ]


@dataclass(frozen=True, slots=True)
class _CustomCheckMeta:
    check_id: str
    title: str
    remediation_prompt: str = ""
    target_path: str = ""


def _resolve_config_dot_path(cfg_dict: JsonMapping, dot_path: str) -> tuple[bool, object]:
    cur: object = cfg_dict
    for part in dot_path.split("."):
        if isinstance(cur, Mapping) and part in cur:
            nxt: object = cur[part]
            cur = nxt
        else:
            return False, None
    return True, cur


def _custom_result(meta: _CustomCheckMeta, *, passed: bool, detail: str) -> ReadinessCheckResult:
    return ReadinessCheckResult(
        check_id=meta.check_id,
        pillar_id="custom",
        level="L1",
        scope="company",
        mode="deterministic",
        status="passed" if passed else "failed",
        severity="warning",
        title=meta.title,
        detail=detail,
        target_path=meta.target_path,
        remediation_prompt=meta.remediation_prompt,
    )


def _parse_non_negative_int(raw: object, *, default: int) -> int | None:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


def _eval_custom_state_metric(
    meta: _CustomCheckMeta, entry: JsonMapping, ctx: ReadinessProbeContext
) -> ReadinessCheckResult:
    metric = str(entry.get("metric") or "").strip()
    expected = _parse_non_negative_int(entry.get("expected"), default=-1)
    if expected is None or expected < 0:
        return _custom_result(
            meta,
            passed=False,
            detail="Field 'expected' must be a non-negative integer for state_metric.",
        )
    if metric == "active_agents_gte":
        actual = len(ctx.active_agents)
        return _custom_result(
            meta,
            passed=actual >= expected,
            detail=f"active_agents={actual} (expected >= {expected}).",
        )
    if metric == "policies_gte":
        actual = len(ctx.policies)
        return _custom_result(
            meta,
            passed=actual >= expected,
            detail=f"policies={actual} (expected >= {expected}).",
        )
    if metric == "open_danger_signals_eq":
        actual = ctx.open_danger_signal_count
        return _custom_result(
            meta,
            passed=actual == expected,
            detail=f"open_danger_signals={actual} (expected == {expected}).",
        )
    return _custom_result(
        _CustomCheckMeta(
            check_id=meta.check_id,
            title=meta.title,
            remediation_prompt=("Use active_agents_gte, policies_gte, or open_danger_signals_eq."),
        ),
        passed=False,
        detail=f"Unsupported state_metric '{metric}'.",
    )


def _eval_one_custom_criterion(
    entry: JsonMapping,
    *,
    ctx: ReadinessProbeContext,
    repo: RepoStore,
    cfg_dict: JsonMapping,
) -> ReadinessCheckResult:
    cid = str(entry.get("criterion_id") or "").strip() or "custom_invalid"
    title = str(entry.get("title") or cid).strip()
    kind = str(entry.get("kind") or "").strip()
    rem = str(entry.get("remediation_prompt") or f"Satisfy custom criterion '{cid}'.").strip()
    path = str(entry.get("path") or "").strip().lstrip("/")
    meta = _CustomCheckMeta(check_id=cid, title=title, remediation_prompt=rem, target_path=path)
    if kind == "repo_file_exists":
        min_bytes = _parse_non_negative_int(entry.get("min_bytes"), default=1)
        if min_bytes is None:
            return _custom_result(
                meta,
                passed=False,
                detail="Field 'min_bytes' must be a non-negative integer.",
            )
        text = safe_read_repo_text(repo, path, ref=ctx.default_branch) if path else None
        ok = text is not None and len(text.encode()) >= min_bytes
        return _custom_result(
            meta,
            passed=ok,
            detail=(
                f"File '{path}' present ({len(text.encode())} bytes)."
                if ok and text is not None
                else f"File '{path}' missing or below {min_bytes} bytes."
            ),
        )
    if kind == "config_equals":
        found, actual = _resolve_config_dot_path(cfg_dict, path)
        expected = entry.get("expected")
        return _custom_result(
            meta,
            passed=found and actual == expected,
            detail=f"config.{path}={actual!r} (expected {expected!r}).",
        )
    if kind == "state_metric":
        return _eval_custom_state_metric(
            _CustomCheckMeta(check_id=cid, title=title, remediation_prompt=rem), entry, ctx
        )
    if kind == "semantic_prompt":
        prompt_text = scrub_text(str(entry.get("prompt") or "").strip())[:500]
        detail = (
            f"Custom semantic criterion awaits semantic grader. Prompt: {prompt_text}"
            if prompt_text
            else "Custom semantic criterion awaits semantic grader."
        )
        return ReadinessCheckResult(
            check_id=cid,
            pillar_id="custom",
            level="L1",
            scope="company",
            mode="semantic",
            status="skipped",
            severity="warning",
            title=title,
            detail=detail,
            target_path=path,
            remediation_prompt=rem,
        )
    return _custom_result(
        _CustomCheckMeta(
            check_id=cid,
            title=title,
            remediation_prompt=(
                "Use kind 'repo_file_exists', 'config_equals', 'state_metric', "
                "or 'semantic_prompt'."
            ),
        ),
        passed=False,
        detail=f"Unsupported custom criterion kind '{kind}'.",
    )


def extract_custom_semantic_prompts(ctx: ReadinessProbeContext) -> dict[str, str]:
    """Return scrubbed prompt text keyed by check_id for custom semantic_prompt criteria."""
    raw = ctx.repo_texts.get(CUSTOM_CRITERIA_FILE)
    if raw is None:
        return {}
    parsed = parse_json_object(raw)
    items = parsed.get("criteria")
    if not isinstance(items, list):
        return {}
    prompts: dict[str, str] = {}
    for idx, item in enumerate(items):
        if (
            not isinstance(item, Mapping)
            or str(item.get("kind") or "").strip() != "semantic_prompt"
        ):
            continue
        cid = str(item.get("id") or f"custom_{idx}").strip()
        prompt_text = scrub_text(str(item.get("prompt") or "").strip())[:2000]
        if cid and prompt_text:
            prompts[cid] = prompt_text
    return prompts


def evaluate_custom_criteria(
    ctx: ReadinessProbeContext, *, repo: RepoStore
) -> list[ReadinessCheckResult]:
    """Parse optional .sourdough/readiness_criteria.json separately from L1..L5."""
    raw = ctx.repo_texts.get(CUSTOM_CRITERIA_FILE)
    if raw is None:
        return []
    try:
        parsed = parse_json_value(raw)
    except ValueError as exc:
        return [
            _custom_result(
                _CustomCheckMeta(
                    check_id="custom_criteria_parse_error",
                    title="Parse .sourdough/readiness_criteria.json",
                    target_path=CUSTOM_CRITERIA_FILE,
                    remediation_prompt=f"Fix JSON syntax in {CUSTOM_CRITERIA_FILE}.",
                ),
                passed=False,
                detail=f"Invalid JSON in {CUSTOM_CRITERIA_FILE}: {exc}",
            )
        ]
    items = parsed.get("criteria") if isinstance(parsed, dict) else None
    if not isinstance(items, list):
        return [
            _custom_result(
                _CustomCheckMeta(
                    check_id="custom_criteria_schema_error",
                    title="Validate .sourdough/readiness_criteria.json schema",
                    target_path=CUSTOM_CRITERIA_FILE,
                    remediation_prompt=f"Provide a 'criteria' array in {CUSTOM_CRITERIA_FILE}.",
                ),
                passed=False,
                detail=(
                    f"{CUSTOM_CRITERIA_FILE} must contain a JSON object with a 'criteria' list."
                ),
            )
        ]
    cfg_dict = ctx.config.model_dump(mode="json")
    results: list[ReadinessCheckResult] = []
    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            results.append(
                _custom_result(
                    _CustomCheckMeta(
                        check_id=f"custom_criteria_item_{idx}",
                        title=f"Validate custom criterion #{idx}",
                        target_path=CUSTOM_CRITERIA_FILE,
                        remediation_prompt=f"Fix entry #{idx} in {CUSTOM_CRITERIA_FILE}.",
                    ),
                    passed=False,
                    detail=f"Entry #{idx} in {CUSTOM_CRITERIA_FILE} must be a JSON object.",
                )
            )
            continue
        results.append(
            _eval_one_custom_criterion(json_dict(item), ctx=ctx, repo=repo, cfg_dict=cfg_dict)
        )
    return results
