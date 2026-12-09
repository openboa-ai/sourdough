"""Pure anomalous-shift gate and qualitative friction/delight signal classifier."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AuditLogRecord,
    ShiftRecord,
    SignalSeverity,
    WorkEntryRecord,
)
from sourdough.foundation.coverage import CoverageAccumulator
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.json_codec import JsonMapping, JsonObject, json_dict
from sourdough.foundation.scrubbing import scrub_text, scrub_value
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.intelligence.signal_classifier")
_SLUG_RE = re.compile(r"[^a-z0-9:._/-]+")
_SEMANTIC_CLASSIFIER_ERRORS = (
    SourdoughError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
)

FRICTION_KINDS: frozenset[str] = frozenset(
    {
        "context_churn",
        "backtracking",
        "charter_drift",
        "connector_friction",
        "policy_stall",
        "elicitation_loop",
    }
)
DELIGHT_KINDS: frozenset[str] = frozenset({"error_recovery"})
CLUSTER_WINDOW_DAYS = 7
CLUSTER_MIN_SHIFTS = 3
_SHIFT_USAGE_LIMIT = 100
_SHIFT_AUDIT_LIMIT = 200
_WORK_ENTRIES_LIMIT = 200
_WORK_SHIFTS_LIMIT = 100


@dataclass(frozen=True, slots=True)
class SignalServiceConfig:
    """Bounded thresholds governing anomalous-shift gating and 7-day friction clustering."""

    cluster_window_days: int = CLUSTER_WINDOW_DAYS
    cluster_min_shifts: int = CLUSTER_MIN_SHIFTS
    high_request_threshold: int = 25
    high_token_threshold: int = 120_000
    min_feedback_rounds_for_anomaly: int = 2
    max_sample_shift_ids: int = 10


@dataclass(frozen=True, slots=True)
class ClassifiedShiftSignal:
    """Normalized qualitative friction or delight signal extracted from one anomalous shift."""

    category: Literal["friction", "delight"]
    kind: str
    root_cause: str
    resource_ref: str
    summary: str
    severity: SignalSeverity = "warning"
    crystallize_skill_candidate: bool = False
    details: JsonMapping = field(default_factory=dict)


class SemanticShiftClassifier(Protocol):
    """Optional budget-capped semantic classifier receiving strictly scrubbed shift bundles."""

    def classify(self, scrubbed_bundle: JsonMapping) -> Sequence[ClassifiedShiftSignal]: ...


@dataclass(frozen=True, slots=True)
class ShiftAnomalyCheck:
    """$0 deterministic anomaly gate output for a single settled shift."""

    anomalous: bool
    reasons: tuple[str, ...]
    is_error_recovery: bool
    shift: ShiftRecord
    usage_tokens: int
    usage_requests: int
    denied_audits: tuple[AuditLogRecord, ...]
    work_entries: tuple[WorkEntryRecord, ...]
    prior_failed_shifts: int
    coverage: JsonMapping


def _norm_slug(raw: str, fallback: str) -> str:
    cleaned = _SLUG_RE.sub("_", raw.strip().lower()).strip("_")
    return cleaned[:96] if cleaned else fallback


def _latest_distress_and_recovery_state(
    shift: ShiftRecord,
    work_shifts: Sequence[ShiftRecord],
    entries: Sequence[WorkEntryRecord],
) -> tuple[int, bool, int]:
    """Return (prior_failed_count, is_unrecovered_distress, last_prior_succeeded_end_ns)."""
    prior_failed = [
        s
        for s in work_shifts
        if s.shift_id != shift.shift_id
        and s.started_at_ns < shift.started_at_ns
        and s.status in {"failed", "timed_out"}
    ]
    prior_succeeded = [
        s
        for s in work_shifts
        if s.shift_id != shift.shift_id
        and s.started_at_ns < shift.started_at_ns
        and s.status == "succeeded"
        and not s.no_op
    ]
    distress_marks: list[int] = [s.started_at_ns for s in prior_failed]
    distress_marks.extend(
        e.created_at_ns
        for e in entries
        if e.kind in {"review_feedback", "escalation"} and e.created_at_ns < shift.started_at_ns
    )
    latest_distress = max(distress_marks, default=None)
    already_recovered = latest_distress is not None and any(
        s.started_at_ns > latest_distress for s in prior_succeeded
    )
    last_ok_end = max(
        ((s.finished_at_ns or s.started_at_ns) for s in prior_succeeded),
        default=-1,
    )
    has_unrecovered = latest_distress is not None and not already_recovered
    return len(prior_failed), has_unrecovered, last_ok_end


@dataclass(frozen=True, slots=True)
class _AnomalyMetrics:
    total_reqs: int
    total_tokens: int
    denied: Sequence[AuditLogRecord]
    recent_entries: Sequence[WorkEntryRecord]
    has_unrecovered_distress: bool


def _compute_anomaly_reasons(
    shift: ShiftRecord,
    metrics: _AnomalyMetrics,
    cfg: SignalServiceConfig,
) -> tuple[tuple[str, ...], bool]:
    reasons: list[str] = []
    if shift.status != "succeeded":
        reasons.append(f"shift_status:{shift.status}")
    if metrics.total_reqs >= cfg.high_request_threshold:
        reasons.append("high_llm_requests")
    if metrics.total_tokens >= cfg.high_token_threshold:
        reasons.append("high_token_burn")
    if any(a.reason_code == "thrashing_detected" for a in metrics.denied):
        reasons.append("thrashing_detected")
    if any(a.outcome == "denied" and a.reason_code != "thrashing_detected" for a in metrics.denied):
        reasons.append("policy_denials")
    fb_count = sum(1 for e in metrics.recent_entries if e.kind == "review_feedback")
    esc_count = sum(1 for e in metrics.recent_entries if e.kind == "escalation")
    elicit_count = sum(1 for e in metrics.recent_entries if e.kind == "elicitation")
    if fb_count >= cfg.min_feedback_rounds_for_anomaly:
        reasons.append("repeated_review_feedback")
    if esc_count >= 1:
        reasons.append("work_escalated")
    if elicit_count >= 2:
        reasons.append("repeated_elicitation")
    is_recovery = (
        shift.status == "succeeded"
        and not shift.no_op
        and bool(shift.work_id)
        and metrics.has_unrecovered_distress
    )
    if is_recovery:
        reasons.append("error_recovery")
    return tuple(reasons), is_recovery


def is_anomalous_shift(
    state: StateStore,
    shift_id: str,
    *,
    config: SignalServiceConfig | None = None,
) -> ShiftAnomalyCheck | None:
    """Strictly $0 anomaly gate over SQLite; clean succeeded shifts return anomalous=False."""
    cfg = config or SignalServiceConfig()
    cov = CoverageAccumulator()
    with state.begin_read() as ro:
        shift = ro.scheduler.get_shift(shift_id)
        if shift is None:
            return None
        usage_rows = list(ro.ledger.list_usage(shift_id=shift_id, limit=_SHIFT_USAGE_LIMIT))
        cov.observe_bounded_query("shift_usage", returned=len(usage_rows), limit=_SHIFT_USAGE_LIMIT)
        audit_rows = list(ro.audit.list_entries(shift_id=shift_id, limit=_SHIFT_AUDIT_LIMIT))
        cov.observe_bounded_query("shift_audit", returned=len(audit_rows), limit=_SHIFT_AUDIT_LIMIT)
        work_entries: list[WorkEntryRecord] = []
        work_shifts: list[ShiftRecord] = []
        if shift.work_id:
            work_entries = list(
                ro.collab.list_recent_work_entries(shift.work_id, limit=_WORK_ENTRIES_LIMIT)
            )
            cov.observe_bounded_query(
                "work_entries", returned=len(work_entries), limit=_WORK_ENTRIES_LIMIT
            )
            work_shifts = list(
                ro.scheduler.list_shifts(work_id=shift.work_id, limit=_WORK_SHIFTS_LIMIT)
            )
            cov.observe_bounded_query(
                "work_shifts", returned=len(work_shifts), limit=_WORK_SHIFTS_LIMIT
            )

    total_reqs = sum(u.request_count for u in usage_rows)
    total_tokens = sum(u.input_tokens + u.output_tokens for u in usage_rows)
    denied = tuple(a for a in audit_rows if a.outcome in {"denied", "error"})
    prior_failed, has_unrecovered, last_ok_end = _latest_distress_and_recovery_state(
        shift, work_shifts, work_entries
    )
    end_ts = shift.finished_at_ns or shift.started_at_ns
    recent_entries = [e for e in work_entries if last_ok_end < e.created_at_ns <= end_ts]
    reasons, is_recovery = _compute_anomaly_reasons(
        shift,
        _AnomalyMetrics(
            total_reqs=total_reqs,
            total_tokens=total_tokens,
            denied=denied,
            recent_entries=recent_entries,
            has_unrecovered_distress=has_unrecovered,
        ),
        cfg,
    )
    return ShiftAnomalyCheck(
        anomalous=bool(reasons),
        reasons=reasons,
        is_error_recovery=is_recovery,
        shift=shift,
        usage_tokens=total_tokens,
        usage_requests=total_reqs,
        denied_audits=denied,
        work_entries=tuple(recent_entries),
        prior_failed_shifts=prior_failed,
        coverage=cov.to_dict(),
    )


def _extract_audit_friction(
    denied_audits: Sequence[AuditLogRecord], default_ref: str
) -> list[ClassifiedShiftSignal]:
    out: list[ClassifiedShiftSignal] = []
    for rec in denied_audits:
        res = scrub_text(rec.resource or default_ref)
        act_low = rec.action.lower()
        code_low = (rec.reason_code or "").lower()
        if code_low == "thrashing_detected":
            out.append(
                ClassifiedShiftSignal(
                    category="friction",
                    kind="backtracking",
                    root_cause=_norm_slug(f"thrashing:{rec.action}", "thrashing"),
                    resource_ref=res,
                    summary=f"Thrashing detected on '{rec.action}' against '{res}'.",
                )
            )
        elif "protected_path" in code_low or "charter" in res.lower() or ".sourdough/" in res:
            out.append(
                ClassifiedShiftSignal(
                    category="friction",
                    kind="charter_drift",
                    root_cause=_norm_slug(f"charter_boundary:{code_low or act_low}", "charter"),
                    resource_ref=res,
                    summary=f"Protected boundary denial on '{res}' ({rec.reason_code}).",
                )
            )
        elif act_low.startswith("connector.") or res.startswith("connector:"):
            out.append(
                ClassifiedShiftSignal(
                    category="friction",
                    kind="connector_friction",
                    root_cause=_norm_slug(f"connector:{code_low or act_low}", "connector_error"),
                    resource_ref=res,
                    summary=f"Connector friction on '{res}' during '{rec.action}'.",
                )
            )
        elif rec.outcome == "denied":
            out.append(
                ClassifiedShiftSignal(
                    category="friction",
                    kind="policy_stall",
                    root_cause=_norm_slug(f"policy:{rec.action}", "policy_denied"),
                    resource_ref=res,
                    summary=f"Policy stall on '{rec.action}' ({rec.reason_code or 'denied'}).",
                )
            )
    return out


def _extract_deterministic_signals(anomaly: ShiftAnomalyCheck) -> list[ClassifiedShiftSignal]:
    shift = anomaly.shift
    default_ref = f"work:{shift.work_id}" if shift.work_id else f"agent:{shift.agent_id}"
    signals: list[ClassifiedShiftSignal] = []
    if anomaly.is_error_recovery and shift.status == "succeeded":
        cause = "recovered_after_failure" if anomaly.prior_failed_shifts > 0 else "recovered_review"
        signals.append(
            ClassifiedShiftSignal(
                category="delight",
                kind="error_recovery",
                root_cause=cause,
                resource_ref=default_ref,
                summary=(
                    f"Verified recovery on {default_ref} (shift {shift.shift_id}) — "
                    "candidate for Stage-2 SKILL.md crystallization."
                ),
                severity="info",
                crystallize_skill_candidate=True,
                details={"prior_failed_shifts": anomaly.prior_failed_shifts},
            )
        )
        if set(anomaly.reasons) == {"error_recovery"}:
            return signals

    signals.extend(_extract_audit_friction(anomaly.denied_audits, default_ref))
    if "repeated_elicitation" in anomaly.reasons:
        signals.append(
            ClassifiedShiftSignal(
                category="friction",
                kind="elicitation_loop",
                root_cause="repeated_elicitation",
                resource_ref=default_ref,
                summary=f"Repeated elicitation loop observed on {default_ref}.",
            )
        )
    if "repeated_review_feedback" in anomaly.reasons or "work_escalated" in anomaly.reasons:
        signals.append(
            ClassifiedShiftSignal(
                category="friction",
                kind="backtracking",
                root_cause="repeated_review_rework",
                resource_ref=default_ref,
                summary=f"Repeated review rework or escalation detected on {default_ref}.",
            )
        )
    err_low = (shift.error_code or "").lower()
    if shift.status != "succeeded" or (
        "high_llm_requests" in anomaly.reasons or "high_token_burn" in anomaly.reasons
    ):
        kind = (
            "connector_friction"
            if any(tok in err_low for tok in ("connector", "outbox", "schema_drift", "ssrf"))
            else "context_churn"
        )
        cause = _norm_slug(err_low or shift.status, "context_churn")
        signals.append(
            ClassifiedShiftSignal(
                category="friction",
                kind=kind,
                root_cause=cause,
                resource_ref=default_ref,
                summary=(
                    f"Shift '{shift.shift_id}' experienced {kind} ({cause}; "
                    f"reqs={anomaly.usage_requests}, tokens={anomaly.usage_tokens})."
                ),
            )
        )
    return signals


def _build_scrubbed_bundle(anomaly: ShiftAnomalyCheck) -> JsonObject:
    raw: JsonObject = {
        "shift_id": anomaly.shift.shift_id,
        "status": anomaly.shift.status,
        "error_code": anomaly.shift.error_code or "",
        "work_id": anomaly.shift.work_id or "",
        "reasons": list(anomaly.reasons),
        "usage_requests": anomaly.usage_requests,
        "usage_tokens": anomaly.usage_tokens,
        "prior_failed_shifts": anomaly.prior_failed_shifts,
        "denied_actions": [
            {"action": a.action, "resource": a.resource, "reason_code": a.reason_code}
            for a in anomaly.denied_audits[:12]
        ],
    }
    return scrub_value(raw)


_VALID_SEVERITIES: frozenset[str] = frozenset({"info", "warning", "danger"})


def sanitize_classified_signal(sig: ClassifiedShiftSignal) -> ClassifiedShiftSignal | None:
    """Validate category/kind/severity and scrub all text/details on a classified signal."""
    if sig.category not in {"friction", "delight"}:
        return None
    if sig.category == "friction" and sig.kind not in FRICTION_KINDS:
        return None
    if sig.category == "delight" and sig.kind not in DELIGHT_KINDS:
        return None
    eff_severity: SignalSeverity = (
        sig.severity
        if sig.severity in _VALID_SEVERITIES
        else ("info" if sig.category == "delight" else "warning")
    )
    scrubbed_details = scrub_value(json_dict(sig.details))
    return ClassifiedShiftSignal(
        category=sig.category,
        kind=sig.kind,
        root_cause=_norm_slug(sig.root_cause, sig.kind),
        resource_ref=scrub_text(sig.resource_ref.strip())[:160],
        summary=scrub_text(sig.summary.strip())[:400],
        severity=eff_severity,
        crystallize_skill_candidate=bool(sig.crystallize_skill_candidate),
        details=scrubbed_details,
    )


def _is_grounded_shift_signal(clean: ClassifiedShiftSignal, anomaly: ShiftAnomalyCheck) -> bool:
    """Gate delight & recovery signals on authoritative shift outcome and distress evidence."""
    if clean.category != "delight":
        return True
    if anomaly.shift.status != "succeeded" or anomaly.shift.no_op:
        return False
    return not (clean.kind == "error_recovery" and not anomaly.is_error_recovery)


def classify_shift_signals(
    anomaly: ShiftAnomalyCheck,
    *,
    semantic_classifier: SemanticShiftClassifier | None = None,
) -> tuple[ClassifiedShiftSignal, ...]:
    """Extract scrubbed friction and delight signals; semantic classifier fails closed."""
    if not anomaly.anomalous:
        return ()
    candidates = _extract_deterministic_signals(anomaly)
    if semantic_classifier is not None:
        try:
            extra = semantic_classifier.classify(_build_scrubbed_bundle(anomaly))
            candidates.extend(extra)
        except _SEMANTIC_CLASSIFIER_ERRORS as exc:
            _log.warning("semantic_shift_classifier_failed", error=str(exc))
    seen: set[tuple[str, str, str, str]] = set()
    deduped: list[ClassifiedShiftSignal] = []
    for raw in candidates:
        clean = sanitize_classified_signal(raw)
        if clean is None or not _is_grounded_shift_signal(clean, anomaly):
            continue
        key = (clean.category, clean.kind, clean.root_cause, clean.resource_ref)
        if key not in seen:
            seen.add(key)
            deduped.append(clean)
    return tuple(deduped)
