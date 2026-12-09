"""3-Stage Dreaming & Memory Consolidation planner ($0 skip, contrastive digests, safe cursors)."""

from __future__ import annotations

import os
import pathlib
from collections.abc import Mapping, Sequence
from typing import Unpack

from sourdough.agent.state_dir import AgentStateDir
from sourdough.foundation.contracts.execution import (
    ConsolidationFeedbackInput,
    ConsolidationOutcomeInput,
    ConsolidationPlan,
    CursorAdvanceOptions,
    SessionRecord,
)
from sourdough.foundation.json_codec import JsonObject, dump_json, parse_json_object
from sourdough.foundation.scrubbing import scrub_value

MAX_CONSOLIDATION_DIGEST_BYTES = 24 * 1024
MAX_OUTCOME_DIGEST_BYTES = 16 * 1024
MAX_FEEDBACK_DIGEST_BYTES = 12 * 1024


def _pack_jsonl_lines_tail(lines: Sequence[str], max_bytes: int) -> bytes:
    """Pack newest JSONL lines within max_bytes without splitting UTF-8 or corrupting line 1."""
    if not lines or max_bytes <= 0:
        return b""
    kept: list[bytes] = []
    total = 0
    for line in reversed(lines):
        encoded = (line + "\n").encode("utf-8")
        if len(encoded) > max_bytes:
            if not kept:
                # Truncate single oversized line gracefully into valid JSON summary.
                fallback = (
                    dump_json(
                        {"truncated": True, "preview": line[: max(64, max_bytes // 2)]},
                        sort_keys=False,
                    )
                    + "\n"
                ).encode("utf-8")
                if len(fallback) <= max_bytes:
                    kept.append(fallback)
            break
        if total + len(encoded) > max_bytes:
            break
        kept.append(encoded)
        total += len(encoded)
    kept.reverse()
    return b"".join(kept)


def _is_consolidation_shift(recs: Sequence[SessionRecord]) -> bool:
    for rec in recs:
        if rec.data.get("shift_kind") == "consolidation":
            return True
        if rec.data.get("session_scope") == "consolidation":
            return True
        receipt = rec.data.get("receipt")
        if isinstance(receipt, Mapping):
            if receipt.get("shift_kind") == "consolidation":
                return True
            if receipt.get("session_scope") == "consolidation":
                return True
    return False


def _compact_shift_entry(recs: Sequence[SessionRecord]) -> JsonObject:
    """Emit compact structured ShiftReceipt data without 4 KiB raw stdout/stderr tails."""
    end_rec = next((r for r in reversed(recs) if r.kind == "shift_end"), recs[-1])
    receipt = end_rec.data.get("receipt")
    if isinstance(receipt, Mapping):
        compact: JsonObject = {
            "shift_id": end_rec.shift_id,
            "occurred_at_ns": end_rec.occurred_at_ns,
            "session_scope": receipt.get("session_scope", end_rec.data.get("session_scope", "")),
            "status": receipt.get("status", end_rec.data.get("status", "")),
            "error_code": receipt.get("error_code"),
            "mutating_action_count": receipt.get("mutating_action_count", 0),
            "actions": receipt.get("actions", []),
            "changed_files": receipt.get("changed_files", []),
            "branches_pushed": receipt.get("branches_pushed", []),
            "outcome_summary": receipt.get("outcome_summary", ""),
        }
        return scrub_value(compact)
    cleaned: JsonObject = {
        k: v for k, v in end_rec.data.items() if k not in {"stdout_tail", "stderr_tail"}
    }
    return {
        "shift_id": end_rec.shift_id,
        "kind": end_rec.kind,
        "occurred_at_ns": end_rec.occurred_at_ns,
        "data": scrub_value(cleaned),
    }


class ConsolidationPlanner:
    """Manages per-agent Dreaming cursors strictly in Plane 1 AgentStateDir."""

    def __init__(self, data_dir: pathlib.Path) -> None:
        self._data_dir = data_dir

    def _read_cursor_doc(self, agent_id: str) -> JsonObject:
        path = AgentStateDir(self._data_dir, agent_id).cursor_path
        if not path.exists():
            return {}
        return parse_json_object(path.read_text(encoding="utf-8"))

    def _write_cursor_doc(self, agent_id: str, doc: Mapping[str, object]) -> None:
        state_dir = AgentStateDir(self._data_dir, agent_id)
        state_dir.ensure_dirs()
        tmp = state_dir.cursor_path.with_suffix(".json.tmp")
        payload = dump_json(dict(doc), sort_keys=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(state_dir.cursor_path)

    def read_cursor(self, agent_id: str) -> str | None:
        val = self._read_cursor_doc(agent_id).get("last_consolidated_shift_id")
        return str(val) if val else None

    def read_outcome_cursor(self, agent_id: str) -> int:
        val = self._read_cursor_doc(agent_id).get("last_consolidated_entry_id")
        return int(val) if isinstance(val, int) else 0

    def read_feedback_cursor(self, agent_id: str) -> int:
        val = self._read_cursor_doc(agent_id).get("last_consolidated_feedback_id")
        return int(val) if isinstance(val, int) else 0

    def read_audit_denied_cursor(self, agent_id: str) -> int:
        val = self._read_cursor_doc(agent_id).get("last_consolidated_audit_denied_ns")
        return int(val) if isinstance(val, int) else 0

    def advance_cursor(
        self,
        agent_id: str,
        shift_id: str | None,
        *,
        updated_at_ns: int,
        **opts: Unpack[CursorAdvanceOptions],
    ) -> None:
        """Advance cursors atomically STRICTLY after Git push succeeds; clears diversion hold."""
        outcome_entry_id = opts.get("outcome_entry_id")
        feedback_entry_id = opts.get("feedback_entry_id")
        audit_denied_ns = opts.get("audit_denied_ns")
        prev = self._read_cursor_doc(agent_id)
        next_shift = shift_id or prev.get("last_consolidated_shift_id")
        prev_entry = prev.get("last_consolidated_entry_id")
        next_entry = (
            outcome_entry_id
            if outcome_entry_id is not None
            else (int(prev_entry) if isinstance(prev_entry, int) else 0)
        )
        prev_fb = prev.get("last_consolidated_feedback_id")
        next_fb = (
            feedback_entry_id
            if feedback_entry_id is not None
            else (int(prev_fb) if isinstance(prev_fb, int) else 0)
        )
        prev_audit = prev.get("last_consolidated_audit_denied_ns")
        prev_audit_int = int(prev_audit) if isinstance(prev_audit, int) else 0
        next_audit = (
            max(prev_audit_int, audit_denied_ns) if audit_denied_ns is not None else prev_audit_int
        )
        self._write_cursor_doc(
            agent_id,
            {
                "last_consolidated_shift_id": next_shift,
                "last_consolidated_entry_id": next_entry,
                "last_consolidated_feedback_id": next_fb,
                "last_consolidated_audit_denied_ns": next_audit,
                "updated_at_ns": updated_at_ns,
            },
        )

    def record_diversion(
        self,
        agent_id: str,
        branch: str,
        *,
        shift_id: str | None,
        updated_at_ns: int,
    ) -> None:
        """Hold cursors while suppressing redundant re-runs until new activity arrives."""
        prev = dict(self._read_cursor_doc(agent_id))
        prev["diverted_branch"] = branch
        prev["diverted_at_shift_id"] = shift_id
        prev["diverted_at_ns"] = updated_at_ns
        self._write_cursor_doc(agent_id, prev)

    def _build_shift_digest(
        self, agent_id: str, recent_records: Sequence[SessionRecord]
    ) -> tuple[list[str], bytes]:
        cursor = self.read_cursor(agent_id)
        shifts_seen: list[str] = []
        by_shift: dict[str, list[SessionRecord]] = {}
        for rec in recent_records:
            if rec.shift_id not in by_shift:
                shifts_seen.append(rec.shift_id)
                by_shift[rec.shift_id] = []
            by_shift[rec.shift_id].append(rec)

        start_idx = shifts_seen.index(cursor) + 1 if cursor and cursor in shifts_seen else 0
        active_shifts: list[str] = []
        digest_lines: list[str] = []
        for sid in shifts_seen[start_idx:]:
            recs = by_shift[sid]
            if _is_consolidation_shift(recs):
                continue
            if any(r.kind == "shift_end" and bool(r.data.get("no_op", False)) for r in recs):
                continue
            active_shifts.append(sid)
            digest_lines.append(
                dump_json(_compact_shift_entry(recs), sort_keys=True, ensure_ascii=False)
            )
        return active_shifts, _pack_jsonl_lines_tail(digest_lines, MAX_CONSOLIDATION_DIGEST_BYTES)

    def _build_outcome_digest(
        self, agent_id: str, recent_outcomes: Sequence[ConsolidationOutcomeInput]
    ) -> tuple[int | None, int, bytes]:
        after_id = self.read_outcome_cursor(agent_id)
        fresh = [o for o in recent_outcomes if o.entry_id > after_id]
        if not fresh:
            return None, 0, b""
        lines = [
            dump_json(
                {
                    "entry_id": o.entry_id,
                    "work_id": o.work_id,
                    "title": o.title,
                    "expected_outcome": o.expected_outcome,
                    "outcome_status": o.outcome_status,
                    "summary": o.summary,
                    "body": o.body,
                    "meta": scrub_value(dict(o.meta)),
                    "created_at_ns": o.created_at_ns,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            for o in fresh
        ]
        packed = _pack_jsonl_lines_tail(lines, MAX_OUTCOME_DIGEST_BYTES)
        return max(o.entry_id for o in fresh), len(fresh), packed

    def _build_feedback_digest(
        self, agent_id: str, recent_feedback: Sequence[ConsolidationFeedbackInput]
    ) -> tuple[int | None, int | None, int, bytes]:
        after_id = self.read_feedback_cursor(agent_id)
        after_audit_ns = self.read_audit_denied_cursor(agent_id)
        fresh = [
            f
            for f in recent_feedback
            if (f.source_kind == "audit_denied" and f.created_at_ns > after_audit_ns)
            or (f.source_kind != "audit_denied" and f.entry_id > after_id)
        ]
        if not fresh:
            return None, None, 0, b""
        lines = [
            dump_json(
                {
                    "entry_id": f.entry_id,
                    "source_kind": f.source_kind,
                    "work_id": f.work_id,
                    "summary": scrub_value(f.summary),
                    "body": scrub_value(f.body),
                    "created_at_ns": f.created_at_ns,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            for f in fresh
        ]
        positive_ids = [f.entry_id for f in fresh if f.entry_id > 0]
        newest_id = max(positive_ids) if positive_ids else None
        audit_times = [f.created_at_ns for f in fresh if f.source_kind == "audit_denied"]
        newest_audit_ns = max(audit_times) if audit_times else None
        packed = _pack_jsonl_lines_tail(lines, MAX_FEEDBACK_DIGEST_BYTES)
        return newest_id, newest_audit_ns, len(fresh), packed

    def plan(
        self,
        agent_id: str,
        recent_records: Sequence[SessionRecord],
        *,
        recent_outcomes: Sequence[ConsolidationOutcomeInput] = (),
        recent_feedback: Sequence[ConsolidationFeedbackInput] = (),
        min_shifts: int = 1,
    ) -> ConsolidationPlan:
        """Return should_run=False ($0 skip) when below activity threshold or awaiting diversion."""
        active_shifts, shift_bytes = self._build_shift_digest(agent_id, recent_records)
        newest_entry, outcome_count, outcome_bytes = self._build_outcome_digest(
            agent_id, recent_outcomes
        )
        newest_fb, newest_audit_ns, feedback_count, feedback_bytes = self._build_feedback_digest(
            agent_id, recent_feedback
        )
        newest_shift = active_shifts[-1] if active_shifts else None

        # Suppress redundant re-runs after a >50% diversion until genuinely new activity arrives.
        doc = self._read_cursor_doc(agent_id)
        diverted_shift = doc.get("diverted_at_shift_id")
        if (
            diverted_shift
            and newest_shift == diverted_shift
            and outcome_count == 0
            and feedback_count == 0
        ):
            return ConsolidationPlan(should_run=False)

        shift_threshold = max(1, min_shifts)
        feedback_threshold = 2 if shift_threshold > 1 else 1
        meets_threshold = (
            len(active_shifts) >= shift_threshold
            or outcome_count >= 1
            or feedback_count >= feedback_threshold
        )
        if not meets_threshold:
            return ConsolidationPlan(should_run=False)
        return ConsolidationPlan(
            should_run=True,
            newest_shift_id=newest_shift,
            digest_bytes=shift_bytes,
            activity_shift_count=len(active_shifts),
            newest_outcome_entry_id=newest_entry,
            outcome_digest_bytes=outcome_bytes,
            outcome_count=outcome_count,
            newest_feedback_entry_id=newest_fb,
            newest_audit_denied_ns=newest_audit_ns,
            feedback_digest_bytes=feedback_bytes,
            feedback_count=feedback_count,
        )
