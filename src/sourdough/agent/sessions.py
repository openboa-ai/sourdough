"""Canonical Plane 1 JSONL SessionStore under AgentStateDir (never mounted in Plane 2)."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Sequence

from sourdough.agent.state_dir import AgentStateDir
from sourdough.foundation.contracts.execution import SessionRecord
from sourdough.foundation.scrubbing import scrub_value
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.sessions")


class JsonlSessionStore:
    """Appends and reads redacted Shift transcript records strictly under AgentStateDir."""

    def __init__(self, data_dir: pathlib.Path) -> None:
        self._data_dir = data_dir

    def _session_file(self, agent_id: str, shift_id: str) -> pathlib.Path:
        state_dir = AgentStateDir(self._data_dir, agent_id)
        state_dir.ensure_dirs()
        return state_dir.sessions_dir / f"{shift_id}.jsonl"

    def append(self, agent_id: str, record: SessionRecord) -> None:
        path = self._session_file(agent_id, record.shift_id)
        line = json.dumps(
            {
                "shift_id": record.shift_id,
                "agent_id": record.agent_id,
                "occurred_at_ns": record.occurred_at_ns,
                "kind": record.kind,
                "data": scrub_value(dict(record.data)),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def read_recent(self, agent_id: str, *, limit: int = 50) -> Sequence[SessionRecord]:
        state_dir = AgentStateDir(self._data_dir, agent_id)
        if not state_dir.sessions_dir.exists():
            return ()
        cap = max(1, limit)
        files = sorted(
            state_dir.sessions_dir.glob("*.jsonl"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        chunks: list[list[SessionRecord]] = []
        collected = 0
        for path in files:
            recs = self._read_file(path)
            if not recs:
                continue
            chunks.append(recs)
            collected += len(recs)
            if collected >= cap:
                break
        ordered: list[SessionRecord] = []
        for recs in reversed(chunks):
            ordered.extend(recs)
        return ordered[-cap:]

    def read_shift(self, agent_id: str, shift_id: str) -> Sequence[SessionRecord]:
        if not shift_id or "/" in shift_id or "\\" in shift_id or ".." in shift_id:
            return ()
        state_dir = AgentStateDir(self._data_dir, agent_id)
        path = state_dir.sessions_dir / f"{shift_id}.jsonl"
        if not path.is_file():
            return ()
        return self._read_file(path)

    @staticmethod
    def _parse_line(raw: str) -> SessionRecord:
        row = json.loads(raw)
        if not isinstance(row, dict):
            raise TypeError("Session JSONL row must be an object.")
        return SessionRecord(
            shift_id=str(row["shift_id"]),
            agent_id=str(row["agent_id"]),
            occurred_at_ns=int(row["occurred_at_ns"]),
            kind=row["kind"],
            data=row.get("data") or {},
        )

    @staticmethod
    def _read_file(path: pathlib.Path) -> list[SessionRecord]:
        records: list[SessionRecord] = []
        raw_text = path.read_bytes().decode("utf-8", errors="replace")
        for line_no, raw in enumerate(raw_text.splitlines(), start=1):
            if not raw.strip():
                continue
            try:
                records.append(JsonlSessionStore._parse_line(raw))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                _log.warning(
                    "session_jsonl_corrupt_line_skipped",
                    path=str(path),
                    line=line_no,
                    error=str(exc),
                )
        return records
