"""Canonical Plane 1 JSONL SessionStore under AgentStateDir (never mounted in Plane 2)."""

from __future__ import annotations

import pathlib
import threading
from collections.abc import Mapping, Sequence
from typing import Literal

from sourdough.agent.state_dir import AgentStateDir
from sourdough.foundation.contracts.execution import SessionRecord
from sourdough.foundation.json_codec import dump_json, json_dict, parse_json_object
from sourdough.foundation.scrubbing import scrub_value
from sourdough.foundation.telemetry import get_logger

DEFAULT_MAX_SESSION_FILES = 500
_log = get_logger("sourdough.sessions")
SessionRecordKind = Literal["shift_start", "assistant", "action_call", "error", "shift_end"]


def _parse_session_kind(value: object) -> SessionRecordKind:
    match value:
        case "shift_start" | "assistant" | "action_call" | "error" | "shift_end":
            return value
        case _:
            raise ValueError(f"Unsupported session record kind: {value!r}")


class JsonlSessionStore:
    """Appends and reads redacted Shift transcript records with bounded rolling retention."""

    def __init__(
        self, data_dir: pathlib.Path, *, max_files: int = DEFAULT_MAX_SESSION_FILES
    ) -> None:
        self._data_dir = data_dir
        self._max_files = max(1, max_files)
        self._lock = threading.Lock()
        self._index: dict[str, list[str]] = {}
        self._dir_mtime_ns: dict[str, int] = {}

    def _session_file(self, agent_id: str, shift_id: str) -> pathlib.Path:
        state_dir = AgentStateDir(self._data_dir, agent_id)
        state_dir.ensure_dirs()
        return state_dir.sessions_dir / f"{shift_id}.jsonl"

    def _sync_index_locked(self, agent_id: str, sessions_dir: pathlib.Path) -> list[str]:
        try:
            current_mtime = sessions_dir.stat().st_mtime_ns
        except OSError:
            self._index.pop(agent_id, None)
            self._dir_mtime_ns.pop(agent_id, None)
            return []
        if agent_id in self._index and self._dir_mtime_ns.get(agent_id) == current_mtime:
            return self._index[agent_id]
        files = sorted(
            sessions_dir.glob("*.jsonl"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
        )
        names = [p.name for p in files]
        self._index[agent_id] = names
        self._dir_mtime_ns[agent_id] = current_mtime
        return names

    def _record_and_prune_locked(
        self, agent_id: str, sessions_dir: pathlib.Path, filename: str
    ) -> None:
        names = self._index.get(agent_id)
        if names is None:
            names = self._sync_index_locked(agent_id, sessions_dir)
        if filename in names:
            names.remove(filename)
        names.append(filename)
        while len(names) > self._max_files:
            oldest = names.pop(0)
            try:
                (sessions_dir / oldest).unlink(missing_ok=True)
            except OSError as exc:
                _log.warning("session_jsonl_prune_failed", path=oldest, error=str(exc))
        try:
            self._dir_mtime_ns[agent_id] = sessions_dir.stat().st_mtime_ns
        except OSError:
            self._dir_mtime_ns.pop(agent_id, None)

    def append(self, agent_id: str, record: SessionRecord) -> None:
        path = self._session_file(agent_id, record.shift_id)
        line = dump_json(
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
        with self._lock:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            self._record_and_prune_locked(agent_id, path.parent, path.name)

    def read_recent(self, agent_id: str, *, limit: int = 50) -> Sequence[SessionRecord]:
        state_dir = AgentStateDir(self._data_dir, agent_id)
        sessions_dir = state_dir.sessions_dir
        if not sessions_dir.exists():
            return ()
        cap = max(1, limit)
        with self._lock:
            ordered_names = list(reversed(self._sync_index_locked(agent_id, sessions_dir)))
        chunks: list[list[SessionRecord]] = []
        collected = 0
        for name in ordered_names:
            path = sessions_dir / name
            if not path.is_file():
                continue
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
        row = parse_json_object(raw, strict=True)
        occ_raw = row["occurred_at_ns"]
        if isinstance(occ_raw, bool) or not isinstance(occ_raw, (int, str)):
            raise TypeError("Session JSONL occurred_at_ns must be an int.")
        raw_data = row.get("data")
        if raw_data is not None and not isinstance(raw_data, Mapping):
            raise TypeError("Session JSONL data must be an object.")
        return SessionRecord(
            shift_id=str(row["shift_id"]),
            agent_id=str(row["agent_id"]),
            occurred_at_ns=int(occ_raw),
            kind=_parse_session_kind(row["kind"]),
            data=json_dict(raw_data),
        )

    @staticmethod
    def _read_file(path: pathlib.Path) -> list[SessionRecord]:
        records: list[SessionRecord] = []
        try:
            raw_text = path.read_bytes().decode("utf-8", errors="replace")
        except FileNotFoundError:
            return records
        for line_no, raw in enumerate(raw_text.splitlines(), start=1):
            if not raw.strip():
                continue
            try:
                records.append(JsonlSessionStore._parse_line(raw))
            except (KeyError, TypeError, ValueError) as exc:
                _log.warning(
                    "session_jsonl_corrupt_line_skipped",
                    path=str(path),
                    line=line_no,
                    error=str(exc),
                )
        return records
