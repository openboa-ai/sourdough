"""Guardrailed Memory Consolidation planner: $0 skip, shift & outcome digests, post-push cursor."""

from __future__ import annotations

import json
import os
import pathlib
from collections.abc import Sequence

from sourdough.agent.state_dir import AgentStateDir
from sourdough.foundation.contracts.execution import (
    ConsolidationOutcomeInput,
    ConsolidationPlan,
    SessionRecord,
)
from sourdough.foundation.scrubbing import scrub_value

MAX_CONSOLIDATION_DIGEST_BYTES = 24 * 1024
MAX_OUTCOME_DIGEST_BYTES = 16 * 1024


class ConsolidationPlanner:
    """Manages per-agent Consolidation cursors strictly in Plane 1 AgentStateDir (ADR-19/43)."""

    def __init__(self, data_dir: pathlib.Path) -> None:
        self._data_dir = data_dir

    def _read_cursor_doc(self, agent_id: str) -> dict[str, object]:
        path = AgentStateDir(self._data_dir, agent_id).cursor_path
        if not path.exists():
            return {}
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}

    def read_cursor(self, agent_id: str) -> str | None:
        val = self._read_cursor_doc(agent_id).get("last_consolidated_shift_id")
        return str(val) if val else None

    def read_outcome_cursor(self, agent_id: str) -> int:
        val = self._read_cursor_doc(agent_id).get("last_consolidated_entry_id")
        return int(val) if isinstance(val, int) else 0

    def advance_cursor(
        self,
        agent_id: str,
        shift_id: str | None,
        *,
        updated_at_ns: int,
        outcome_entry_id: int | None = None,
    ) -> None:
        """Advance shift and/or outcome cursor atomically STRICTLY after Git push succeeds."""
        state_dir = AgentStateDir(self._data_dir, agent_id)
        state_dir.ensure_dirs()
        prev = self._read_cursor_doc(agent_id)
        next_shift = shift_id or prev.get("last_consolidated_shift_id")
        prev_entry = prev.get("last_consolidated_entry_id")
        next_entry = (
            outcome_entry_id
            if outcome_entry_id is not None
            else (int(prev_entry) if isinstance(prev_entry, int) else 0)
        )
        tmp = state_dir.cursor_path.with_suffix(".json.tmp")
        payload = json.dumps(
            {
                "last_consolidated_shift_id": next_shift,
                "last_consolidated_entry_id": next_entry,
                "updated_at_ns": updated_at_ns,
            },
            sort_keys=True,
        )
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, state_dir.cursor_path)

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
            if any(r.kind == "shift_end" and bool(r.data.get("no_op", False)) for r in recs):
                continue
            active_shifts.append(sid)
            for rec in recs:
                digest_lines.append(
                    json.dumps(
                        {
                            "shift_id": rec.shift_id,
                            "kind": rec.kind,
                            "occurred_at_ns": rec.occurred_at_ns,
                            "data": scrub_value(dict(rec.data)),
                        },
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                )
        raw = ("\n".join(digest_lines) + "\n").encode("utf-8") if digest_lines else b""
        return active_shifts, raw[-MAX_CONSOLIDATION_DIGEST_BYTES:]

    def _build_outcome_digest(
        self, agent_id: str, recent_outcomes: Sequence[ConsolidationOutcomeInput]
    ) -> tuple[int | None, int, bytes]:
        after_id = self.read_outcome_cursor(agent_id)
        fresh = [o for o in recent_outcomes if o.entry_id > after_id]
        if not fresh:
            return None, 0, b""
        lines = [
            json.dumps(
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
        raw = ("\n".join(lines) + "\n").encode("utf-8")
        return max(o.entry_id for o in fresh), len(fresh), raw[-MAX_OUTCOME_DIGEST_BYTES:]

    def plan(
        self,
        agent_id: str,
        recent_records: Sequence[SessionRecord],
        *,
        recent_outcomes: Sequence[ConsolidationOutcomeInput] = (),
    ) -> ConsolidationPlan:
        """Return should_run=False ($0 skip) only if zero new shifts AND zero new work outcomes."""
        active_shifts, shift_bytes = self._build_shift_digest(agent_id, recent_records)
        newest_entry, outcome_count, outcome_bytes = self._build_outcome_digest(
            agent_id, recent_outcomes
        )
        if not active_shifts and outcome_count == 0:
            return ConsolidationPlan(should_run=False)
        return ConsolidationPlan(
            should_run=True,
            newest_shift_id=active_shifts[-1] if active_shifts else None,
            digest_bytes=shift_bytes,
            activity_shift_count=len(active_shifts),
            newest_outcome_entry_id=newest_entry,
            outcome_digest_bytes=outcome_bytes,
            outcome_count=outcome_count,
        )
