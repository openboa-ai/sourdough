"""SignalService: operational_signals lifecycle and 7-day rolling friction RSI loop."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.company.governance import (
    AuditEventInput,
    AuditService,
    is_board_actor,
    resolve_executive_from_provider,
)
from sourdough.company.intelligence.signal_classifier import (
    CLUSTER_MIN_SHIFTS,
    CLUSTER_WINDOW_DAYS,
    DELIGHT_KINDS,
    FRICTION_KINDS,
    ClassifiedShiftSignal,
    SemanticShiftClassifier,
    ShiftAnomalyCheck,
    SignalServiceConfig,
    classify_shift_signals,
    is_anomalous_shift,
    sanitize_classified_signal,
)
from sourdough.company.work import CreateWorkInput, WorkBoardService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AuditLogRecord,
    OperationalSignalRecord,
    SignalCategory,
    SignalSeverity,
    SignalStatus,
)
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    is_board_principal,
)
from sourdough.foundation.coverage import CoverageAccumulator
from sourdough.foundation.errors import PolicyDeniedError, ValidationFailedError
from sourdough.foundation.scrubbing import scrub_text, scrub_value
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.intelligence.signals")
_DAY_NS = 24 * 60 * 60 * 1_000_000_000
FRICTION_SAMPLE_ACTION = "signal.friction_sample"
_SHIFT_AUDIT_LIMIT = 200
_CLUSTER_SAMPLES_LIMIT = 2000


@dataclass(frozen=True, slots=True)
class ShiftSignalAnalysisResult:
    """Outcome of evaluating one shift through the anomaly gate and 7-day RSI clustering loop."""

    anomalous: bool
    shift_id: str
    signals_recorded: tuple[OperationalSignalRecord, ...] = ()
    clusters_triggered: tuple[OperationalSignalRecord, ...] = ()
    remediation_work_ids: tuple[str, ...] = ()
    delight_signals: tuple[OperationalSignalRecord, ...] = ()


def serialize_signal_record(rec: OperationalSignalRecord) -> dict[str, Any]:
    """Serialize OperationalSignalRecord into an API/DTO-ready dictionary."""
    try:
        parsed = json.loads(rec.details_json or "{}")
    except json.JSONDecodeError:
        parsed = {}
    details = parsed if isinstance(parsed, dict) else {"raw": parsed}
    return {
        "signal_id": rec.signal_id,
        "category": rec.category,
        "severity": rec.severity,
        "dedupe_key": rec.dedupe_key,
        "resource_ref": rec.resource_ref,
        "status": rec.status,
        "summary": rec.summary,
        "details": details,
        "detected_at_ns": rec.detected_at_ns,
        "updated_at_ns": rec.updated_at_ns,
        "acked_by": rec.acked_by,
        "resolved_at_ns": rec.resolved_at_ns,
    }


@dataclass(frozen=True, slots=True)
class SignalServiceHooks:
    """Optional collaborators for SignalService (work board, config, audit, transport, grader)."""

    work_board: WorkBoardService | None = None
    config_provider: Callable[[], RuntimeConfig] | None = None
    audit: AuditService | None = None
    transport: EventTransport | None = None
    semantic_classifier: SemanticShiftClassifier | None = None
    config: SignalServiceConfig | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


class SignalService:
    """Plane 1 operational_signals manager and 7-day rolling friction-to-remediation RSI loop."""

    def __init__(
        self,
        *,
        state: StateStore,
        hooks: SignalServiceHooks | None = None,
        work_board: WorkBoardService | None = None,
        config_provider: Callable[[], RuntimeConfig] | None = None,
        audit: AuditService | None = None,
        semantic_classifier: SemanticShiftClassifier | None = None,
        config: SignalServiceConfig | None = None,
        clock: Clock | None = None,
    ) -> None:
        h = hooks or SignalServiceHooks()
        self._state = state
        self._work_board = work_board if work_board is not None else h.work_board
        self._config_provider = (
            config_provider if config_provider is not None else h.config_provider
        )
        self._audit = audit if audit is not None else h.audit
        self._transport = h.transport
        self._semantic_classifier = (
            semantic_classifier if semantic_classifier is not None else h.semantic_classifier
        )
        self._cfg = config or h.config or SignalServiceConfig()
        self._clock: Clock = clock or h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()

    async def _publish_signal_event(
        self, *, topic: str, record: OperationalSignalRecord, now_ns: int
    ) -> None:
        if self._transport is None:
            return
        try:
            await self._transport.publish(
                EventEnvelope(
                    event_id=self._ids.new_id("ev"),
                    topic=topic,
                    source="sourdough.intelligence.signals",
                    actor_id="system",
                    resource_ref=f"signal:{record.signal_id}",
                    dedupe_key=f"{topic}:{record.signal_id}:{now_ns}",
                    occurred_at_ns=now_ns,
                    payload={
                        "signal_id": record.signal_id,
                        "category": record.category,
                        "severity": record.severity,
                        "status": record.status,
                        "dedupe_key": record.dedupe_key,
                        "resource_ref": record.resource_ref,
                    },
                )
            )
        except Exception as exc:
            _log.warning("signal_event_publish_failed", topic=topic, error=str(exc))

    def _assert_operator_actor(self, actor_id: str, action: str) -> str:
        clean = actor_id.strip()
        if not clean:
            raise PolicyDeniedError(f"Actor is required for '{action}'.")
        if clean == "system":
            return clean
        if self._config_provider is not None:
            if not is_board_actor(clean, self._config_provider()):
                raise PolicyDeniedError(f"Actor '{clean}' is not authorized for '{action}'.")
        elif not is_board_principal(clean):
            raise PolicyDeniedError(f"Actor '{clean}' is not authorized for '{action}'.")
        return clean

    def emit_signal(
        self,
        *,
        category: SignalCategory,
        severity: SignalSeverity,
        dedupe_key: str,
        summary: str,
        resource_ref: str = "",
        details: Mapping[str, Any] | None = None,
        actor_id: str = "system",
    ) -> tuple[OperationalSignalRecord, bool]:
        """Scrub and atomically upsert an active operational signal."""
        clean_key = dedupe_key.strip()
        clean_summary = scrub_text(summary.strip())
        if not clean_key or not clean_summary:
            raise ValidationFailedError("Operational signal requires non-empty dedupe_key/summary.")
        now_ns = self._clock.now_ns()
        scrubbed_details = scrub_value(dict(details or {}))
        details_json = json.dumps(
            scrubbed_details if isinstance(scrubbed_details, Mapping) else {},
            sort_keys=True,
            ensure_ascii=False,
        )
        rec = OperationalSignalRecord(
            signal_id=self._ids.new_id("sig"),
            category=category,
            severity=severity,
            dedupe_key=clean_key,
            resource_ref=scrub_text(resource_ref.strip()),
            status="open",
            summary=clean_summary,
            details_json=details_json,
            detected_at_ns=now_ns,
            updated_at_ns=now_ns,
        )
        with self._state.begin_write() as uow:
            saved, created = uow.signals.upsert_active(rec)
            if self._audit is not None and actor_id != "system":
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="signal.emit",
                        resource=f"signal:{saved.signal_id}",
                        outcome="allowed",
                        reason_code=category,
                        metadata={"dedupe_key": clean_key, "created": created},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        return saved, created

    def list_signals(
        self,
        *,
        status: SignalStatus | None = None,
        category: SignalCategory | None = None,
        severity: SignalSeverity | None = None,
        resource_ref: str | None = None,
        since_ns: int | None = None,
        limit: int = 100,
    ) -> tuple[tuple[OperationalSignalRecord, ...], dict[str, Any]]:
        """List operational signals with SQL-pushed filters and explicit CoverageAccumulator."""
        bounded = max(1, min(int(limit), 500))
        cov = CoverageAccumulator()
        with self._state.begin_read() as ro:
            rows = list(
                ro.signals.list(
                    status=status,
                    category=category,
                    severity=severity,
                    resource_ref=resource_ref,
                    since_ns=since_ns,
                    limit=bounded,
                )
            )
        cov.observe_bounded_query("operational_signals", returned=len(rows), limit=bounded)
        return tuple(rows), cov.to_dict()

    def ack_signal(self, signal_id: str, *, actor_id: str) -> OperationalSignalRecord:
        """Atomically acknowledge an open operational signal with synchronous audit logging."""
        clean_actor = self._assert_operator_actor(actor_id, "signal.ack")
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            updated = uow.signals.ack(signal_id, acked_by=clean_actor, now_ns=now_ns)
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=clean_actor,
                        action="signal.ack",
                        resource=f"signal:{signal_id}",
                        outcome="allowed",
                        reason_code="signal_acked",
                        metadata={"category": updated.category, "dedupe_key": updated.dedupe_key},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        return updated

    def resolve_signal(
        self, signal_id: str, *, actor_id: str, note: str = ""
    ) -> OperationalSignalRecord:
        """Atomically resolve an operational signal with synchronous audit logging."""
        clean_actor = self._assert_operator_actor(actor_id, "signal.resolve")
        clean_note = scrub_text(note.strip())
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            updated = uow.signals.resolve(
                signal_id, resolved_by=clean_actor, now_ns=now_ns, note=clean_note
            )
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=clean_actor,
                        action="signal.resolve",
                        resource=f"signal:{signal_id}",
                        outcome="allowed",
                        reason_code="signal_resolved",
                        metadata={
                            "category": updated.category,
                            "dedupe_key": updated.dedupe_key,
                            "note": clean_note,
                        },
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        return updated

    def _record_friction_sample_if_new(
        self, shift_id: str, sig: ClassifiedShiftSignal, *, now_ns: int
    ) -> None:
        cov = CoverageAccumulator()
        with self._state.begin_write() as uow:
            existing = list(uow.audit.list_entries(shift_id=shift_id, limit=_SHIFT_AUDIT_LIMIT))
            cov.observe_bounded_query(
                "shift_friction_samples", returned=len(existing), limit=_SHIFT_AUDIT_LIMIT
            )
            for row in existing:
                if row.action != FRICTION_SAMPLE_ACTION:
                    continue
                try:
                    meta = json.loads(row.metadata_redacted_json or "{}")
                except json.JSONDecodeError:
                    meta = {}
                if (
                    isinstance(meta, dict)
                    and meta.get("kind") == sig.kind
                    and meta.get("root_cause") == sig.root_cause
                    and meta.get("resource_ref") == sig.resource_ref
                ):
                    return
            payload = {
                "kind": sig.kind,
                "root_cause": sig.root_cause,
                "resource_ref": sig.resource_ref,
                "shift_id": shift_id,
                "summary": sig.summary,
            }
            uow.audit.append(
                AuditLogRecord(
                    audit_id=self._ids.new_id("aud"),
                    occurred_at_ns=now_ns,
                    actor_id="system",
                    shift_id=shift_id,
                    action=FRICTION_SAMPLE_ACTION,
                    resource=sig.resource_ref or f"shift:{shift_id}",
                    outcome="allowed",
                    reason_code=f"{sig.kind}:{sig.root_cause}",
                    trace_id="",
                    metadata_redacted_json=json.dumps(payload, sort_keys=True, ensure_ascii=False),
                )
            )
            uow.commit()

    def _collect_cluster_shift_ids(
        self, *, root_cause: str, resource_ref: str, dedupe_key: str, now_ns: int
    ) -> tuple[list[str], dict[str, Any]]:
        cov = CoverageAccumulator()
        since_ns = max(0, now_ns - self._cfg.cluster_window_days * _DAY_NS)
        with self._state.begin_read() as ro:
            samples = list(
                ro.audit.list_by_action(
                    FRICTION_SAMPLE_ACTION, since_ns=since_ns, limit=_CLUSTER_SAMPLES_LIMIT
                )
            )
            cov.observe_bounded_query(
                "friction_samples", returned=len(samples), limit=_CLUSTER_SAMPLES_LIMIT
            )
            last_resolved = ro.signals.latest_resolved_at_ns(dedupe_key) or 0
        matched_shifts: list[str] = []
        seen: set[str] = set()
        for row in samples:
            if row.occurred_at_ns <= last_resolved:
                continue
            try:
                meta = json.loads(row.metadata_redacted_json or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(meta, dict):
                continue
            if meta.get("root_cause") == root_cause and meta.get("resource_ref") == resource_ref:
                sid = str(meta.get("shift_id") or row.shift_id or "")
                if sid and sid not in seen:
                    seen.add(sid)
                    matched_shifts.append(sid)
        return matched_shifts, cov.to_dict()

    def _resolve_active_executive_id(self) -> str | None:
        exec_id = resolve_executive_from_provider(self._config_provider)
        with self._state.begin_read() as ro:
            ag = ro.agents.get(exec_id)
        return exec_id if (ag is not None and ag.status == "active") else None

    def _existing_remediation_work_id(self, dedupe_key: str) -> str | None:
        with self._state.begin_read() as ro:
            existing_sig = ro.signals.get_active_by_dedupe_key(dedupe_key)
        if existing_sig is None:
            return None
        try:
            prev_meta = json.loads(existing_sig.details_json or "{}")
        except json.JSONDecodeError:
            return None
        if isinstance(prev_meta, dict):
            raw_wid = prev_meta.get("remediation_work_id")
            if isinstance(raw_wid, str):
                return raw_wid
        return None

    async def _maybe_trigger_cluster(
        self, sig: ClassifiedShiftSignal, *, now_ns: int
    ) -> tuple[OperationalSignalRecord | None, str | None]:
        dedupe_key = f"friction:cluster:{sig.root_cause}:{sig.resource_ref}"
        matched_shifts, coverage = self._collect_cluster_shift_ids(
            root_cause=sig.root_cause,
            resource_ref=sig.resource_ref,
            dedupe_key=dedupe_key,
            now_ns=now_ns,
        )
        if len(matched_shifts) < self._cfg.cluster_min_shifts:
            return None, None
        existing_work_id = self._existing_remediation_work_id(dedupe_key)
        samples = matched_shifts[: self._cfg.max_sample_shift_ids]
        details: dict[str, Any] = {
            "kind": sig.kind,
            "root_cause": sig.root_cause,
            "resource_ref": sig.resource_ref,
            "shift_count": len(matched_shifts),
            "sample_shift_ids": samples,
            "window_days": self._cfg.cluster_window_days,
            "coverage": coverage,
        }
        if existing_work_id:
            details["remediation_work_id"] = existing_work_id
        summary = (
            f"Recurring friction cluster ({sig.kind}/{sig.root_cause}) on '{sig.resource_ref}': "
            f"{len(matched_shifts)} anomalous shifts in {self._cfg.cluster_window_days}d."
        )
        cluster_rec, _ = self.emit_signal(
            category="friction",
            severity="warning",
            dedupe_key=dedupe_key,
            resource_ref=sig.resource_ref,
            summary=summary,
            details=details,
        )
        work_id = existing_work_id
        if self._work_board is not None and not work_id:
            work, _ = await self._work_board.create_item(
                CreateWorkInput(
                    title=scrub_text(
                        f"Remediate recurring friction: {sig.root_cause} on {sig.resource_ref}"
                    )[:160],
                    description=scrub_text(
                        f"Automated RSI remediation from friction cluster "
                        f"'{cluster_rec.signal_id}'.\n"
                        f"- Kind: {sig.kind}\n- Root cause: {sig.root_cause}\n"
                        f"- Resource: {sig.resource_ref}\n"
                        f"- Distinct shifts ({self._cfg.cluster_window_days}d): "
                        f"{len(matched_shifts)}\n"
                        f"- Sample shift IDs: {', '.join(samples)}\n"
                        "Resolve the underlying structural cause and verify friction drop."
                    ),
                    priority=1,
                    created_by="system",
                    assignee_id=self._resolve_active_executive_id(),
                    idempotency_key=f"friction-remediation:{cluster_rec.signal_id}",
                )
            )
            work_id = work.work_id
            details["remediation_work_id"] = work_id
            cluster_rec, _ = self.emit_signal(
                category="friction",
                severity="warning",
                dedupe_key=dedupe_key,
                resource_ref=sig.resource_ref,
                summary=summary,
                details=details,
            )
        await self._publish_signal_event(
            topic="signal.friction_cluster", record=cluster_rec, now_ns=now_ns
        )
        return cluster_rec, work_id

    async def record_shift_signals_and_cluster(
        self,
        shift_id: str,
        *,
        explicit_signals: Sequence[ClassifiedShiftSignal] | None = None,
    ) -> ShiftSignalAnalysisResult:
        """Analyze settled shift ($0 on clean shifts), record evidence, and cluster >= 3 in 7d."""
        now_ns = self._clock.now_ns()
        sample_ts = now_ns
        if explicit_signals is None:
            anomaly = is_anomalous_shift(self._state, shift_id, config=self._cfg)
            if anomaly is None or not anomaly.anomalous:
                return ShiftSignalAnalysisResult(anomalous=False, shift_id=shift_id)
            shift_ts = anomaly.shift.finished_at_ns or anomaly.shift.started_at_ns
            sample_ts = min(now_ns, shift_ts) if shift_ts > 0 else now_ns
            classified = classify_shift_signals(
                anomaly, semantic_classifier=self._semantic_classifier
            )
        else:
            classified = tuple(
                s for raw in explicit_signals if (s := sanitize_classified_signal(raw))
            )
            if not classified:
                return ShiftSignalAnalysisResult(anomalous=False, shift_id=shift_id)

        recorded: list[OperationalSignalRecord] = []
        clusters: list[OperationalSignalRecord] = []
        delights: list[OperationalSignalRecord] = []
        remediation_ids: list[str] = []
        for sig in classified:
            if sig.category == "delight":
                delight_rec, _ = self.emit_signal(
                    category="delight",
                    severity="info",
                    dedupe_key=f"delight:{sig.kind}:{shift_id}",
                    resource_ref=sig.resource_ref,
                    summary=sig.summary,
                    details={
                        "shift_id": shift_id,
                        "kind": sig.kind,
                        "root_cause": sig.root_cause,
                        "crystallize_skill_candidate": sig.crystallize_skill_candidate,
                        **dict(sig.details),
                    },
                )
                await self._publish_signal_event(
                    topic="signal.delight_recorded", record=delight_rec, now_ns=now_ns
                )
                delights.append(delight_rec)
                recorded.append(delight_rec)
                continue
            self._record_friction_sample_if_new(shift_id, sig, now_ns=sample_ts)
            cluster_rec, work_id = await self._maybe_trigger_cluster(sig, now_ns=now_ns)
            if cluster_rec is not None:
                clusters.append(cluster_rec)
                recorded.append(cluster_rec)
            if work_id is not None and work_id not in remediation_ids:
                remediation_ids.append(work_id)
        return ShiftSignalAnalysisResult(
            anomalous=True,
            shift_id=shift_id,
            signals_recorded=tuple(recorded),
            clusters_triggered=tuple(clusters),
            remediation_work_ids=tuple(remediation_ids),
            delight_signals=tuple(delights),
        )


__all__ = [
    "CLUSTER_MIN_SHIFTS",
    "CLUSTER_WINDOW_DAYS",
    "DELIGHT_KINDS",
    "FRICTION_KINDS",
    "FRICTION_SAMPLE_ACTION",
    "ClassifiedShiftSignal",
    "SemanticShiftClassifier",
    "ShiftAnomalyCheck",
    "ShiftSignalAnalysisResult",
    "SignalService",
    "SignalServiceConfig",
    "SignalServiceHooks",
    "classify_shift_signals",
    "is_anomalous_shift",
    "serialize_signal_record",
]
