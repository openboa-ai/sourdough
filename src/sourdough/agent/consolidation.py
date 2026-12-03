"""Guardrailed Memory Consolidation planner: $0 idle skip, digest staging & post-push cursor."""

from __future__ import annotations

import json
import os
import pathlib
from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.agent.state_dir import AgentStateDir
from sourdough.foundation.contracts.execution import SessionRecord
from sourdough.foundation.scrubbing import scrub_value

MAX_CONSOLIDATION_DIGEST_BYTES = 24 * 1024


@dataclass(frozen=True, slots=True)
class ConsolidationPlan:
    """Decision whether to skip Consolidation at $0 or stage a redacted session digest."""

    should_run: bool
    newest_shift_id: str | None = None
    digest_bytes: bytes = b""
    activity_shift_count: int = 0


class ConsolidationPlanner:
    """Manages per-agent Consolidation cursors strictly in Plane 1 AgentStateDir (REQ-AGT-08)."""

    def __init__(self, data_dir: pathlib.Path) -> None:
        self._data_dir = data_dir

    def read_cursor(self, agent_id: str) -> str | None:
        path = AgentStateDir(self._data_dir, agent_id).cursor_path
        if not path.exists():
            return None
        parsed = json.loads(path.read_text(encoding="utf-8"))
        val = parsed.get("last_consolidated_shift_id")
        return str(val) if val else None

    def advance_cursor(self, agent_id: str, shift_id: str, *, updated_at_ns: int) -> None:
        """Advance cursor atomically STRICTLY after Consolidation Git push succeeds."""
        state_dir = AgentStateDir(self._data_dir, agent_id)
        state_dir.ensure_dirs()
        tmp = state_dir.cursor_path.with_suffix(".json.tmp")
        payload = json.dumps(
            {"last_consolidated_shift_id": shift_id, "updated_at_ns": updated_at_ns},
            sort_keys=True,
        )
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, state_dir.cursor_path)

    def plan(self, agent_id: str, recent_records: Sequence[SessionRecord]) -> ConsolidationPlan:
        """Return should_run=False ($0 skip) if zero non-NO-OP shifts ran since cursor."""
        cursor = self.read_cursor(agent_id)
        shifts_seen: list[str] = []
        by_shift: dict[str, list[SessionRecord]] = {}
        for rec in recent_records:
            if rec.shift_id not in by_shift:
                shifts_seen.append(rec.shift_id)
                by_shift[rec.shift_id] = []
            by_shift[rec.shift_id].append(rec)

        start_idx = 0
        if cursor and cursor in shifts_seen:
            start_idx = shifts_seen.index(cursor) + 1

        active_shifts: list[str] = []
        digest_lines: list[str] = []
        for sid in shifts_seen[start_idx:]:
            recs = by_shift[sid]
            ended_noop = any(
                r.kind == "shift_end" and bool(r.data.get("no_op", False)) for r in recs
            )
            if ended_noop:
                continue
            active_shifts.append(sid)
            for rec in recs:
                line = json.dumps(
                    {
                        "shift_id": rec.shift_id,
                        "kind": rec.kind,
                        "occurred_at_ns": rec.occurred_at_ns,
                        "data": scrub_value(dict(rec.data)),
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                )
                digest_lines.append(line)

        if not active_shifts:
            return ConsolidationPlan(should_run=False)

        raw_digest = ("\n".join(digest_lines) + "\n").encode("utf-8")
        if len(raw_digest) > MAX_CONSOLIDATION_DIGEST_BYTES:
            raw_digest = raw_digest[-MAX_CONSOLIDATION_DIGEST_BYTES:]
        return ConsolidationPlan(
            should_run=True,
            newest_shift_id=active_shifts[-1],
            digest_bytes=raw_digest,
            activity_shift_count=len(active_shifts),
        )
