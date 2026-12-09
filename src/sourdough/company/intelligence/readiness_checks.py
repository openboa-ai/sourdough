"""Pure deterministic $0 Readiness structural checks across L1..L5."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.company.connectors.catalog import (
    deserialize_action_specs,
    resolve_effective_effect_class,
)
from sourdough.company.connectors.http_client import ConnectorCallPolicyConfig, parse_call_policy
from sourdough.company.governance import resolve_executive_id
from sourdough.company.intelligence.readiness_probes import (
    CUSTOM_CRITERIA_FILE,
    LEVEL_LABELS,
    LEVEL_ORDER,
    PILLAR_SPECS,
    CheckMode,
    CheckScope,
    CheckSeverity,
    CheckStatus,
    ReadinessCheckResult,
    ReadinessLevel,
    ReadinessProbeContext,
    build_semantic_check_templates,
    collect_probe_context,
    evaluate_custom_criteria,
)
from sourdough.foundation.checks_config import CHECKS_MANIFEST_FILE, parse_checks_manifest
from sourdough.foundation.contracts.connector_manifest import parse_target_binding
from sourdough.foundation.contracts.state import DerivedAccountBalance
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.json_codec import parse_json_object
from sourdough.foundation.protected_paths import (
    ORACLE_PATH_PREFIX,
    PROTECTED_PATHS_CONFIG_FILE,
    parse_protected_paths_config,
)


@dataclass(frozen=True, slots=True)
class _DetSpec:
    check_id: str
    pillar_id: str
    level: ReadinessLevel
    title: str
    severity: CheckSeverity = "warning"
    scope: CheckScope = "company"
    target_path: str = ""
    remediation_prompt: str = ""


def _det(spec: _DetSpec, *, passed: bool, detail: str) -> ReadinessCheckResult:
    return ReadinessCheckResult(
        check_id=spec.check_id,
        pillar_id=spec.pillar_id,
        level=spec.level,
        scope=spec.scope,
        mode="deterministic",
        status="passed" if passed else "failed",
        severity=spec.severity,
        title=spec.title,
        detail=detail,
        target_path=spec.target_path,
        remediation_prompt=spec.remediation_prompt,
    )


def _eval_l1_checks(ctx: ReadinessProbeContext) -> list[ReadinessCheckResult]:
    charter = (ctx.repo_texts.get("CHARTER.md") or "").strip()
    exec_id = resolve_executive_id(ctx.config)
    active_ids = {a.agent_id for a in ctx.active_agents}
    has_team = bool(ctx.active_agents) and exec_id in active_ids
    return [
        _det(
            _DetSpec(
                "charter_present",
                "charter_authority",
                "L1",
                "Company CHARTER.md authored",
                severity="danger",
                target_path="CHARTER.md",
                remediation_prompt="Author /repo/CHARTER.md with mission and scope.",
            ),
            passed=len(charter) >= 20,
            detail=f"CHARTER.md present ({len(charter)} chars)."
            if len(charter) >= 20
            else "CHARTER.md is missing or shorter than 20 characters.",
        ),
        _det(
            _DetSpec(
                "active_team_present",
                "work_discipline",
                "L1",
                "Active executive and founding team staffed",
                severity="danger",
                remediation_prompt=f"Bootstrap or hire active executive '{exec_id}'.",
            ),
            passed=has_team,
            detail=f"{len(ctx.active_agents)} active agent(s) including executive '{exec_id}'."
            if has_team
            else f"Active executive '{exec_id}' missing ({len(ctx.active_agents)} active).",
        ),
        _det(
            _DetSpec(
                "repo_available",
                "runtime_portability",
                "L1",
                "Authoritative Git repository initialized",
                severity="danger",
                remediation_prompt="Initialize company repository and commit initial layout.",
            ),
            passed=ctx.repo_available and ctx.has_commits,
            detail=f"Repository available on '{ctx.default_branch}' with commits."
            if ctx.repo_available and ctx.has_commits
            else f"Repo unavailable or empty ({ctx.repo_error or 'no commits'}).",
        ),
        _det(
            _DetSpec(
                "state_and_audit_active",
                "observability_health",
                "L1",
                "Policy registry and audit trail seeded",
                remediation_prompt="Seed least-privilege IAM policies for active employees.",
            ),
            passed=len(ctx.policies) >= 1,
            detail=f"{len(ctx.policies)} policy document(s) registered."
            if ctx.policies
            else "No IAM policy documents exist yet.",
        ),
    ]


def _check_protected_paths(ctx: ReadinessProbeContext) -> ReadinessCheckResult:
    raw = ctx.repo_texts.get(PROTECTED_PATHS_CONFIG_FILE)
    if raw is None:
        return _det(
            _DetSpec(
                "protected_paths_configured",
                "charter_authority",
                "L2",
                "Board-only protected paths valid",
                severity="danger",
                target_path=PROTECTED_PATHS_CONFIG_FILE,
                remediation_prompt="Customize protected paths.",
            ),
            passed=True,
            detail="Built-in defaults active (CHARTER.md, .sourdough/checks.json, oracles).",
        )
    try:
        globs = parse_protected_paths_config(raw.encode())
        ok = True
        detail = f"Custom protected paths valid ({len(globs)} glob(s)) plus built-in defaults."
    except ValidationFailedError as exc:
        ok = False
        detail = exc.message
    return _det(
        _DetSpec(
            "protected_paths_configured",
            "charter_authority",
            "L2",
            "Board-only protected paths valid",
            severity="danger",
            target_path=PROTECTED_PATHS_CONFIG_FILE,
            remediation_prompt="Fix protected_paths.json syntax.",
        ),
        passed=ok,
        detail=detail,
    )


def _connector_requires_explicit_read_only(
    conn: ConnectorRecord, ctx: ReadinessProbeContext
) -> bool:
    if conn.name in ctx.connector_requires_explicit_read_only:
        return bool(ctx.connector_requires_explicit_read_only[conn.name])
    if conn.adapter_type == "mcp":
        return True
    if conn.adapter_type == "composite":
        try:
            raw = parse_json_object(conn.config_json or "{}", strict=True)
        except ValueError:
            return True
        channels = raw.get("channels")
        outbound = channels.get("outbound") if isinstance(channels, dict) else None
        if isinstance(outbound, dict) and outbound.get("driver") == "mcp":
            return True
    return False


def _connector_requires_strict_egress(
    conn: ConnectorRecord, pol: ConnectorCallPolicyConfig, ctx: ReadinessProbeContext
) -> bool:
    if conn.ledger_authority == "authoritative":
        return True
    for ov in pol.action_policies.values():
        if ov.effect_class in {"internal_write", "external_commit", "financial_commit"}:
            return True
        if ov.outbox_required is True or ov.read_only is False:
            return True
    req_explicit_ro = _connector_requires_explicit_read_only(conn, ctx)
    for spec in deserialize_action_specs(conn.cached_actions_json):
        if (
            resolve_effective_effect_class(
                spec, requires_explicit_read_only=req_explicit_ro, call_policy=pol
            )
            != "read"
        ):
            return True
    return False


def _check_connector_egress_l2(ctx: ReadinessProbeContext) -> ReadinessCheckResult:
    issues: list[str] = []
    for conn in ctx.connectors:
        if conn.status != "active":
            continue
        try:
            pol = parse_call_policy(parse_json_object(conn.call_policy_json or "{}", strict=True))
            parse_target_binding(conn.target_binding_json)
        except ValidationFailedError, TypeError, ValueError:
            issues.append(f"{conn.name}: invalid call_policy or target_binding")
            continue
        if not pol.allowed_hosts:
            issues.append(f"{conn.name}: empty allowed_hosts")
        if _connector_requires_strict_egress(conn, pol, ctx) and (
            pol.allow_http or pol.allow_private_ips
        ):
            issues.append(
                f"{conn.name}: authoritative/mutating connector allows insecure HTTP or private IPs"
            )
    active_cnt = len([c for c in ctx.connectors if c.status == "active"])
    return _det(
        _DetSpec(
            "connector_egress_safe",
            "connector_egress",
            "L2",
            "Active connector egress allowlists safe",
            severity="danger",
            remediation_prompt=(
                "Set allowed_hosts and disable HTTP/private IPs "
                "on authoritative/mutating connectors."
            ),
        ),
        passed=not issues,
        detail=f"All {active_cnt} active connector(s) comply with egress hygiene."
        if not issues
        else "; ".join(issues[:5]),
    )


def _eval_l2_checks(ctx: ReadinessProbeContext) -> list[ReadinessCheckResult]:
    pol = ctx.config.sandbox.policy
    sbx_ok = pol.read_only_root and not pol.allow_network and pol.frozen and ctx.sandbox_available
    b = ctx.config.budgets
    budgets_ok = b.enabled and b.company_daily_usd_minor > 0 and b.company_daily_tokens > 0
    secrets_ok = ctx.config.secrets.backend in {"file", "keychain"}
    return [
        _det(
            _DetSpec(
                "sandbox_isolation_hardened",
                "runtime_portability",
                "L2",
                "Plane 2 sandbox network/filesystem isolation hardened",
                severity="danger",
                remediation_prompt="Enable read_only_root, allow_network=false, frozen=true.",
            ),
            passed=sbx_ok,
            detail="Sandbox available with read_only_root=true, allow_network=false, frozen=true."
            if sbx_ok
            else (
                f"Sandbox check failed (available={ctx.sandbox_available}, "
                f"read_only_root={pol.read_only_root}, allow_network={pol.allow_network}, "
                f"frozen={pol.frozen}, err={ctx.sandbox_error})."
            ),
        ),
        _check_protected_paths(ctx),
        _det(
            _DetSpec(
                "budgets_enabled_and_bounded",
                "economics_budgets",
                "L2",
                "Daily company USD and token budget ceilings active",
                severity="danger",
                remediation_prompt="Enable budgets in config.json with positive daily caps.",
            ),
            passed=budgets_ok,
            detail=(
                f"Budgets enabled (USD cap={b.company_daily_usd_minor}, "
                f"token cap={b.company_daily_tokens})."
            )
            if budgets_ok
            else "Enable budgets with positive daily USD and token caps.",
        ),
        _det(
            _DetSpec(
                "non_ephemeral_secrets",
                "runtime_portability",
                "L2",
                "Persistent SecretStore backend configured",
                remediation_prompt="Use 'file' or 'keychain' SecretStore backend.",
            ),
            passed=secrets_ok,
            detail=f"Secrets backend is '{ctx.config.secrets.backend}'.",
        ),
        _check_connector_egress_l2(ctx),
    ]


def _parse_repo_checks(ctx: ReadinessProbeContext) -> tuple[bool, bool, int, str]:
    raw = ctx.repo_texts.get(CHECKS_MANIFEST_FILE)
    if raw is None:
        return False, False, 0, "Missing .sourdough/checks.json."
    try:
        manifest = parse_checks_manifest(raw.encode())
    except ValidationFailedError as exc:
        return False, False, 0, exc.message
    return True, bool(manifest.require_verification_for_merge), len(manifest.checks), "ok"


def _eval_l3_checks(ctx: ReadinessProbeContext) -> list[ReadinessCheckResult]:
    checks_ok, _, check_cnt, checks_msg = _parse_repo_checks(ctx)
    file_paths = {f.path for f in ctx.repo_files}
    missing_desks = [
        ag.agent_id
        for ag in ctx.active_agents
        if f"{ag.agent_dir.strip('/')}/AGENTS.md" not in file_paths
    ]
    unbounded_agents = [
        ag.agent_id
        for ag in ctx.active_agents
        if not any(b.binding_kind == "grant" for b in ctx.bindings_by_agent.get(ag.agent_id, ()))
    ]
    danger_count = ctx.open_danger_signal_count
    caps_ok = (
        ctx.config.sandbox.policy.max_llm_requests_per_shift > 0
        and ctx.config.company.max_loop_depth <= 32
        and ctx.config.company.max_review_rounds <= 10
    )
    return [
        _det(
            _DetSpec(
                "checks_manifest_present",
                "verification_review",
                "L3",
                "Repository verification manifest configured",
                target_path=CHECKS_MANIFEST_FILE,
                remediation_prompt="Add checks to .sourdough/checks.json.",
            ),
            passed=checks_ok and check_cnt >= 1,
            detail=f".sourdough/checks.json defines {check_cnt} check(s)."
            if checks_ok and check_cnt >= 1
            else checks_msg,
        ),
        _det(
            _DetSpec(
                "agent_desks_standardized",
                "memory_skills",
                "L3",
                "Every active employee has an AGENTS.md desk manual",
                scope="entity",
                remediation_prompt="Create /repo/agents/<id>/AGENTS.md for active employees.",
            ),
            passed=bool(ctx.active_agents) and not missing_desks,
            detail=f"All {len(ctx.active_agents)} active agent desk manuals present."
            if ctx.active_agents and not missing_desks
            else f"Missing AGENTS.md for: {', '.join(missing_desks) or 'no active agents'}.",
        ),
        _det(
            _DetSpec(
                "least_privilege_boundaries",
                "charter_authority",
                "L3",
                "Active employees carry scoped IAM policy bindings",
                scope="entity",
                remediation_prompt="Bind scoped least-privilege policies to active employees.",
            ),
            passed=bool(ctx.active_agents) and not unbounded_agents,
            detail="Every active employee has active grant bindings."
            if ctx.active_agents and not unbounded_agents
            else f"Missing grant bindings for: {', '.join(unbounded_agents) or 'none'}.",
        ),
        _det(
            _DetSpec(
                "zero_open_danger_signals",
                "observability_health",
                "L3",
                "Zero open danger signals or dead-letter inbox items",
                remediation_prompt="Resolve open danger signals and dead-letter inbox items.",
            ),
            passed=danger_count == 0 and not ctx.dead_letters,
            detail="No open danger signals and no dead-lettered inbox items."
            if danger_count == 0 and not ctx.dead_letters
            else f"{danger_count} danger signal(s), {len(ctx.dead_letters)} dead-letter(s).",
        ),
        _det(
            _DetSpec(
                "turn_and_loop_caps_bounded",
                "economics_budgets",
                "L3",
                "Shift turn, causal loop, and review round ceilings bounded",
                remediation_prompt="Bound shift request, loop depth, and review round caps.",
            ),
            passed=caps_ok,
            detail=(
                f"max_llm_requests={ctx.config.sandbox.policy.max_llm_requests_per_shift}, "
                f"max_loop_depth={ctx.config.company.max_loop_depth}, "
                f"max_review_rounds={ctx.config.company.max_review_rounds}."
            ),
        ),
    ]


def _check_ledger_balanced(balances: Sequence[DerivedAccountBalance]) -> ReadinessCheckResult:
    by_cur: dict[str, list[int]] = {}
    for bal in balances:
        pair = by_cur.setdefault(bal.currency, [0, 0])
        pair[0] += bal.posted_debit_minor
        pair[1] += bal.posted_credit_minor
    imbalanced = [cur for cur, (dr, cr) in by_cur.items() if dr != cr]
    ok = len(balances) >= 2 and not imbalanced
    return _det(
        _DetSpec(
            "ledger_chart_and_balanced",
            "economics_budgets",
            "L4",
            "Double-entry ledger chart initialized and balanced",
            remediation_prompt="Initialize chart of accounts and verify trial balance.",
        ),
        passed=ok,
        detail=(
            f"{len(balances)} ledger account(s); trial balance zero across {len(by_cur)} currency."
        )
        if ok
        else f"Ledger accounts={len(balances)}, imbalanced currencies={imbalanced}.",
    )


def _eval_l4_checks(ctx: ReadinessProbeContext) -> list[ReadinessCheckResult]:
    checks_ok, req_merge, _, checks_msg = _parse_repo_checks(ctx)
    file_paths = {f.path for f in ctx.repo_files}
    has_mem = any(p.endswith(("/MEMORY.md", "/SKILL.md")) for p in file_paths)
    has_val = any(
        w.validation_spec_json is not None or w.outcome_status in {"met", "exceeded"}
        for w in ctx.recent_works
    )
    settled = [s for s in ctx.recent_shifts if s.status != "running"]
    good_shifts = bool(settled) and (
        sum(1 for s in settled if s.status == "succeeded") / len(settled) >= 0.80
    )
    missing_auth_refs = [
        c.name
        for c in ctx.connectors
        if c.status == "active" and c.auth_kind != "none" and not c.secret_ref
    ]
    outbox_clean = not ctx.unknown_outbox and not missing_auth_refs
    return [
        _det(
            _DetSpec(
                "verification_required_for_merge",
                "verification_review",
                "L4",
                "Plane 1 branch verification required for merge",
                severity="danger",
                target_path=CHECKS_MANIFEST_FILE,
                remediation_prompt="Enable require_verification_for_merge.",
            ),
            passed=checks_ok and req_merge,
            detail=".sourdough/checks.json sets require_verification_for_merge=true."
            if checks_ok and req_merge
            else f"Set require_verification_for_merge=true ({checks_msg}).",
        ),
        _check_ledger_balanced(ctx.ledger_balances),
        _det(
            _DetSpec(
                "skills_or_memory_present",
                "memory_skills",
                "L4",
                "Institutional memory or reusable skills committed",
                remediation_prompt="Commit employee MEMORY.md or .agents/skills/*/SKILL.md.",
            ),
            passed=has_mem,
            detail="Found MEMORY.md or SKILL.md artifacts in repository."
            if has_mem
            else "No MEMORY.md or SKILL.md found under repository.",
        ),
        _det(
            _DetSpec(
                "work_validation_or_outcomes_used",
                "work_discipline",
                "L4",
                "Work validation specs, outcomes, or reliable shift history active",
                remediation_prompt="Attach validation specs or record verified work outcomes.",
            ),
            passed=has_val or good_shifts,
            detail=(
                "Verified work validation specs, recorded outcomes, or >= 80% shift success rate."
            )
            if has_val or good_shifts
            else "Attach validation specs, record outcomes, or achieve >= 80% shift success.",
        ),
        _det(
            _DetSpec(
                "connector_outbox_clean",
                "connector_egress",
                "L4",
                "Zero unreconciled outbox items and authenticated connectors wired",
                remediation_prompt="Reconcile outcome_unknown outbox rows and secret_refs.",
            ),
            passed=outbox_clean,
            detail="Connector outbox clean and authenticated connectors carry secret_ref."
            if outbox_clean
            else f"outcome_unknown={len(ctx.unknown_outbox)}, missing_ref={missing_auth_refs}.",
        ),
    ]


def _check_connector_rate_limits_l5(ctx: ReadinessProbeContext) -> ReadinessCheckResult:
    issues: list[str] = []
    for conn in ctx.connectors:
        if conn.status != "active":
            continue
        try:
            pol = parse_call_policy(parse_json_object(conn.call_policy_json or "{}", strict=True))
        except ValidationFailedError, TypeError, ValueError:
            issues.append(f"{conn.name}: invalid call_policy")
            continue
        if not pol.allowed_hosts or pol.rate_limit_rpm <= 0:
            issues.append(f"{conn.name}: requires allowed_hosts and rate_limit_rpm > 0")
        if _connector_requires_strict_egress(conn, pol, ctx) and (
            pol.allow_http or pol.allow_private_ips
        ):
            issues.append(
                f"{conn.name}: authoritative/mutating connector permits HTTP or private IPs"
            )
    return _det(
        _DetSpec(
            "connector_rate_and_circuit_limits",
            "connector_egress",
            "L5",
            "Active connectors enforce rate limits, circuit breakers & strict egress",
            severity="danger",
            remediation_prompt="Set allowed_hosts and rate_limit_rpm > 0 on active connectors.",
        ),
        passed=not issues,
        detail="All active connectors satisfy L5 egress and pace controls."
        if not issues
        else "; ".join(issues[:5]),
    )


def _check_effect_policy_and_bindings_l5(ctx: ReadinessProbeContext) -> ReadinessCheckResult:
    issues: list[str] = []
    for conn in ctx.connectors:
        if conn.status != "active":
            continue
        try:
            binding = parse_target_binding(conn.target_binding_json)
        except ValidationFailedError:
            issues.append(f"{conn.name}: invalid target_binding")
            continue
        if conn.ledger_authority == "authoritative" and not binding.account_label:
            issues.append(
                f"{conn.name}: authoritative connector requires target_binding.account_label"
            )
    eff = ctx.config.company.external_effect_policy
    return _det(
        _DetSpec(
            "external_effect_policy_and_bindings_explicit",
            "charter_authority",
            "L5",
            "External effect policy & connector target bindings explicit",
            severity="danger",
            remediation_prompt="Set target_binding.account_label on authoritative connectors.",
        ),
        passed=not issues,
        detail=(
            f"external_effect_policy explicit (read={eff.read}, "
            f"internal_write={eff.internal_write}, "
            f"external_commit={eff.external_commit}, "
            f"financial_commit={eff.financial_commit}) "
            "and connector target bindings valid."
        )
        if not issues
        else "; ".join(issues[:5]),
    )


def _eval_l5_checks(ctx: ReadinessProbeContext) -> list[ReadinessCheckResult]:
    has_oracle = any(f.path.startswith(ORACLE_PATH_PREFIX) for f in ctx.repo_files)
    has_passed_val = any(w.validation_status == "passed" for w in ctx.recent_works)
    open_blockers_count = ctx.open_blocking_signal_count
    company_paused = "company:all" in ctx.active_pauses
    zero_blockers = open_blockers_count == 0 and not ctx.unknown_outbox and not company_paused
    all_sub = bool(ctx.config.execution_profiles) and all(
        p.billing_mode == "subscription" for p in ctx.config.execution_profiles.values()
    )
    has_rates = bool(ctx.config.llm.rate_cards) or all_sub
    settled = [s for s in ctx.recent_shifts if s.status != "running"]
    succ_rate = (
        (sum(1 for s in settled if s.status == "succeeded") / len(settled)) if settled else 1
    )
    rate_ok = succ_rate >= 0.80
    return [
        _check_effect_policy_and_bindings_l5(ctx),
        _det(
            _DetSpec(
                "held_out_oracles_or_strict_validation",
                "verification_review",
                "L5",
                "Held-out verification oracles or Plane 1 validation proven",
                severity="danger",
                target_path=".sourdough/oracles/",
                remediation_prompt="Author oracles or pass work.validate.",
            ),
            passed=has_oracle or has_passed_val,
            detail="Held-out .sourdough/oracles/** or passed Plane 1 validation receipt verified."
            if has_oracle or has_passed_val
            else "Add a held-out oracle under .sourdough/oracles/ or pass work.validate.",
        ),
        _check_connector_rate_limits_l5(ctx),
        _det(
            _DetSpec(
                "zero_unresolved_friction_or_alerts",
                "observability_health",
                "L5",
                "Zero open operational alerts, friction clusters, or company pause",
                severity="danger",
                remediation_prompt="Resolve open alert/friction signals and resume pauses.",
            ),
            passed=zero_blockers,
            detail="Zero open alert/friction signals, zero unknown outbox, company unpaused."
            if zero_blockers
            else (
                f"open_alert_or_friction={open_blockers_count}, "
                f"outcome_unknown={len(ctx.unknown_outbox)}, paused={company_paused}."
            ),
        ),
        _det(
            _DetSpec(
                "shift_reliability_and_rate_cards",
                "economics_budgets",
                "L5",
                "Cost rate cards configured and shift reliability >= 80%",
                remediation_prompt="Configure llm.rate_cards and stabilize failing shifts.",
            ),
            passed=has_rates and rate_ok,
            detail="Rate cards/subscription billing configured and shift success rate >= 80%."
            if has_rates and rate_ok
            else f"has_rates={has_rates}, shift_reliability_ok={rate_ok}.",
        ),
    ]


def evaluate_deterministic_checks(ctx: ReadinessProbeContext) -> list[ReadinessCheckResult]:
    """Run all 24 deterministic $0 checks across L1..L5."""
    return [
        *_eval_l1_checks(ctx),
        *_eval_l2_checks(ctx),
        *_eval_l3_checks(ctx),
        *_eval_l4_checks(ctx),
        *_eval_l5_checks(ctx),
    ]


__all__ = [
    "CUSTOM_CRITERIA_FILE",
    "LEVEL_LABELS",
    "LEVEL_ORDER",
    "PILLAR_SPECS",
    "CheckMode",
    "CheckScope",
    "CheckSeverity",
    "CheckStatus",
    "ReadinessCheckResult",
    "ReadinessLevel",
    "ReadinessProbeContext",
    "build_semantic_check_templates",
    "collect_probe_context",
    "evaluate_custom_criteria",
    "evaluate_deterministic_checks",
]
