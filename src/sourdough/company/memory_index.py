"""Physically separate sidecar SQLite FTS5 BM25 memory index and Zone 2 shift-end episodic logger.

Sidecar database location:
    <store_dir>/.sourdough-indexes/<company_id>/memory_fts.sqlite (0o700 dir, 0o600 file)

Design invariants:
- Strictly separate from company.sqlite (zero FTS5 virtual/shadow tables in Core DB).
- Schema loaded exclusively from foundation/storage/memory_fts.sql via schema.load_memory_fts_schema_sql().
- Strictly read-only on Desk files during sync_file, drift reconciliation, and rebuild_agent_index.
- Corrupt or missing sidecar files are deleted and lazily rebuilt from {MEMORY.md, memory/} with zero data loss.
- Zone 2 shift-end episodic logger scrubs text through CompanyVault before atomic Desk write.
"""

from __future__ import annotations

import datetime
import logging
import os
import re
import sqlite3
import threading
import weakref
from collections.abc import Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from time import monotonic, time_ns
from typing import Any

from ..errors import DomainRefused
from ..foundation import desk_fs
from ..foundation.contracts import InboxItem, RunOutcome
from ..foundation.logging_utils import get_logger, log_scrubbed
from ..foundation.patterns import session_batch_thread_key
from ..foundation.storage.db import connect_sqlite, write_tx
from ..foundation.storage.schema import load_memory_fts_schema_sql
from .vault import CompanyVault

_LOGGER = get_logger("company.memory_index")

CHUNK_LINES = 40
CHUNK_OVERLAP = 5
CHUNK_STRIDE = CHUNK_LINES - CHUNK_OVERLAP

SEARCH_QUERY_MAX_BYTES = 1_024
SEARCH_PREFIX_MAX_BYTES = 256
SEARCH_MAX_TERMS = 16
SEARCH_MAX_TERM_CHARS = 64
SEARCH_EXECUTION_DEADLINE_SECONDS = 1.5

_FTS_TOKEN_RE = re.compile(r"[^\W_]+(?:[-_][^\W_]+)*", re.UNICODE)
_FTS_RESERVED_OPERATORS = frozenset({"AND", "OR", "NOT", "NEAR"})
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")

_INDEX_LOCKS_GUARD = threading.Lock()
_INDEX_LOCKS: weakref.WeakValueDictionary[str, threading.RLock] = (
    weakref.WeakValueDictionary()
)


def _index_lock(db_path: Path) -> threading.RLock:
    key = str(db_path.resolve())
    with _INDEX_LOCKS_GUARD:
        lock = _INDEX_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _INDEX_LOCKS[key] = lock
        return lock


def _extract_fts5_tokens(query: str) -> list[str]:
    if not isinstance(query, str) or not query.strip():
        return []
    raw_bytes = query.encode("utf-8")
    bounded_query = (
        raw_bytes[:SEARCH_QUERY_MAX_BYTES].decode("utf-8", errors="ignore")
        if len(raw_bytes) > SEARCH_QUERY_MAX_BYTES
        else query
    )
    out: list[str] = []
    seen: set[str] = set()
    for tok in _FTS_TOKEN_RE.findall(bounded_query):
        if tok.upper() in _FTS_RESERVED_OPERATORS:
            continue
        cleaned = tok.replace('"', "")[:SEARCH_MAX_TERM_CHARS]
        if not cleaned:
            continue
        norm_key = cleaned.casefold()
        if norm_key in seen:
            continue
        seen.add(norm_key)
        out.append(cleaned)
        if len(out) >= SEARCH_MAX_TERMS:
            break
    return out


def sanitize_fts5_query(query: str, *, operator: str = "AND") -> str:
    """Sanitize an untrusted search query into a safe FTS5 MATCH expression."""
    tokens = _extract_fts5_tokens(query)
    if not tokens:
        return ""
    quoted = [f'"{tok}"' for tok in tokens]
    if operator.upper() == "OR" and len(quoted) > 1:
        return " OR ".join(quoted)
    return " ".join(quoted)


def chunk_markdown_lines(
    relpath: str, text: str
) -> list[tuple[int, int, int, str, str]]:
    """Split markdown text into 40-line chunks with 5-line overlap (stride 35).

    Daily episodic logs (memory/YYYY-MM-DD.md) are split on ``## [`` episode boundaries so
    no chunk or FTS5 snippet ever straddles a restricted members-only episode and a public episode.
    Returns list of (chunk_index, line_start, line_end, title, content) using 1-based line numbers.
    """
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return []

    heading_at_line: list[str] = []
    active_heading = ""
    for line in lines:
        m = _HEADING_RE.match(line)
        if m:
            active_heading = m.group(1).strip()
        heading_at_line.append(active_heading)

    chunks: list[tuple[int, int, int, str, str]] = []
    chunk_index = 0

    if relpath.startswith("memory/") and relpath.count("/") == 1:
        sections = desk_fs.split_daily_log_sections(text)
        for sec_start, sec_end, _sec_text in sections:
            start = sec_start - 1
            limit_end = min(sec_end, total)
            while start < limit_end:
                end = min(start + CHUNK_LINES, limit_end)
                heading = heading_at_line[start]
                if not heading:
                    for idx in range(start, end):
                        if heading_at_line[idx]:
                            heading = heading_at_line[idx]
                            break
                title = f"{relpath} | {heading}" if heading else relpath
                chunk_body = "\n".join(lines[start:end])
                chunks.append((chunk_index, start + 1, end, title, chunk_body))
                chunk_index += 1
                if end >= limit_end:
                    break
                start += CHUNK_STRIDE
        return chunks

    start = 0
    while start < total:
        end = min(start + CHUNK_LINES, total)
        heading = heading_at_line[start]
        if not heading:
            for idx in range(start, end):
                if heading_at_line[idx]:
                    heading = heading_at_line[idx]
                    break
        title = f"{relpath} | {heading}" if heading else relpath
        chunk_body = "\n".join(lines[start:end])
        chunks.append((chunk_index, start + 1, end, title, chunk_body))
        if end >= total:
            break
        start += CHUNK_STRIDE
        chunk_index += 1
    return chunks


def _escape_like_prefix(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class MemoryIndexStore:
    """Manages per-company rebuildable sidecar SQLite FTS5 memory indexes."""

    def __init__(self, store_dir: Path) -> None:
        self._store_dir = store_dir.absolute()

    def db_path_for(self, company_id: str) -> Path:
        clean_cid = desk_fs.validate_safe_name(company_id, "company_id")
        indexes_root = desk_fs.ensure_private_dir(
            self._store_dir / ".sourdough-indexes"
        )
        company_dir = desk_fs.ensure_private_dir(
            indexes_root / clean_cid, root_boundary=indexes_root
        )
        return company_dir / "memory_fts.sqlite"

    def _delete_sidecar_files(self, db_path: Path) -> None:
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{db_path}{suffix}")
            try:
                if candidate.exists() or candidate.is_symlink():
                    candidate.unlink()
            except OSError:
                pass

    def _open_conn(self, db_path: Path) -> sqlite3.Connection:
        desk_fs.ensure_private_dir(db_path.parent)
        conn = connect_sqlite(db_path, timeout=5.0)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA trusted_schema = OFF")
            has_schema = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_fts_file'"
            ).fetchone()
            if has_schema is None:
                conn.executescript(load_memory_fts_schema_sql())
        except BaseException:
            conn.close()
            raise
        if db_path.exists() and not db_path.is_symlink():
            os.chmod(db_path, 0o600)
        return conn

    def _sync_file_locked(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        principal_id: str,
        desk_root: Path,
        relpath: str,
    ) -> bool:
        norm, _kind = desk_fs.validate_memory_relpath(relpath, mode="index")
        target = desk_fs.resolve_contained_path(desk_root, norm)
        raw_text: str | None = None
        mtime_ns = 0
        with desk_fs.desk_lock(desk_root):
            try:
                raw_text = desk_fs.read_text_strict(desk_root, target, label=norm)
                mtime_ns = int(os.lstat(target).st_mtime_ns)
            except (DomainRefused, FileNotFoundError, OSError):
                raw_text = None

        if raw_text is None:
            self._remove_file_locked(conn, company_id, principal_id, norm)
            return False

        raw_bytes = raw_text.encode("utf-8")
        digest = sha256(raw_bytes).hexdigest()
        size_bytes = len(raw_bytes)
        chunks = chunk_markdown_lines(norm, raw_text)

        with write_tx(conn):
            conn.execute(
                """DELETE FROM memory_fts
                    WHERE company_id = ? AND principal_id = ? AND path = ?""",
                (company_id, principal_id, norm),
            )
            conn.execute(
                """INSERT OR REPLACE INTO memory_fts_file (
                       company_id, principal_id, path, sha256, mtime_ns, bytes
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (company_id, principal_id, norm, digest, mtime_ns, size_bytes),
            )
            if chunks:
                conn.executemany(
                    """INSERT INTO memory_fts (
                           company_id, principal_id, path, chunk_index,
                           line_start, line_end, title, content
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    [
                        (
                            company_id,
                            principal_id,
                            norm,
                            chunk_idx,
                            line_start,
                            line_end,
                            title,
                            body,
                        )
                        for chunk_idx, line_start, line_end, title, body in chunks
                    ],
                )
        return True

    def _remove_file_locked(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        principal_id: str,
        relpath: str,
    ) -> None:
        with write_tx(conn):
            conn.execute(
                """DELETE FROM memory_fts
                    WHERE company_id = ? AND principal_id = ? AND path = ?""",
                (company_id, principal_id, relpath),
            )
            conn.execute(
                """DELETE FROM memory_fts_file
                    WHERE company_id = ? AND principal_id = ? AND path = ?""",
                (company_id, principal_id, relpath),
            )

    def _rebuild_agent_locked(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        principal_id: str,
        desk_root: Path,
    ) -> int:
        # Read all live memory files under desk_lock first, then commit the full rebuild in one tx.
        records: list[
            tuple[str, str, int, int, list[tuple[int, int, int, str, str]]]
        ] = []
        with desk_fs.desk_lock(desk_root):
            files = desk_fs.iter_memory_files(desk_root)
            for rel, path, _st in files:
                try:
                    norm, _kind = desk_fs.validate_memory_relpath(rel, mode="index")
                    raw_text = desk_fs.read_text_strict(desk_root, path, label=norm)
                    mtime_ns = int(os.lstat(path).st_mtime_ns)
                except (DomainRefused, FileNotFoundError, OSError):
                    continue
                raw_bytes = raw_text.encode("utf-8")
                records.append(
                    (
                        norm,
                        sha256(raw_bytes).hexdigest(),
                        mtime_ns,
                        len(raw_bytes),
                        chunk_markdown_lines(norm, raw_text),
                    )
                )

        with write_tx(conn):
            conn.execute(
                "DELETE FROM memory_fts WHERE company_id = ? AND principal_id = ?",
                (company_id, principal_id),
            )
            conn.execute(
                "DELETE FROM memory_fts_file WHERE company_id = ? AND principal_id = ?",
                (company_id, principal_id),
            )
            for norm, digest, mtime_ns, size_bytes, chunks in records:
                conn.execute(
                    """INSERT OR REPLACE INTO memory_fts_file (
                           company_id, principal_id, path, sha256, mtime_ns, bytes
                       ) VALUES (?, ?, ?, ?, ?, ?)""",
                    (company_id, principal_id, norm, digest, mtime_ns, size_bytes),
                )
                if chunks:
                    conn.executemany(
                        """INSERT INTO memory_fts (
                               company_id, principal_id, path, chunk_index,
                               line_start, line_end, title, content
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        [
                            (
                                company_id,
                                principal_id,
                                norm,
                                chunk_idx,
                                line_start,
                                line_end,
                                title,
                                body,
                            )
                            for chunk_idx, line_start, line_end, title, body in chunks
                        ],
                    )
        return len(records)

    def _reconcile_drift_locked(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        principal_id: str,
        desk_root: Path,
    ) -> int:
        with desk_fs.desk_lock(desk_root):
            disk_files = desk_fs.iter_memory_files(desk_root)
        disk_meta = {
            rel: (int(st.st_mtime_ns), int(st.st_size)) for rel, _p, st in disk_files
        }
        rows = conn.execute(
            """SELECT path, mtime_ns, bytes
                 FROM memory_fts_file
                WHERE company_id = ? AND principal_id = ?""",
            (company_id, principal_id),
        ).fetchall()
        indexed_meta = {
            str(r["path"]): (int(r["mtime_ns"]), int(r["bytes"])) for r in rows
        }

        # Prune deleted files.
        for stale_path in sorted(set(indexed_meta) - set(disk_meta)):
            self._remove_file_locked(conn, company_id, principal_id, stale_path)

        # Re-sync added or modified files.
        for rel, meta in sorted(disk_meta.items()):
            if indexed_meta.get(rel) != meta:
                self._sync_file_locked(conn, company_id, principal_id, desk_root, rel)

        count_row = conn.execute(
            """SELECT COUNT(*) AS cnt
                 FROM memory_fts_file
                WHERE company_id = ? AND principal_id = ?""",
            (company_id, principal_id),
        ).fetchone()
        return int(count_row["cnt"]) if count_row is not None else 0

    def sync_file(
        self,
        company_id: str,
        principal_id: str,
        desk_root: Path,
        relpath: str,
    ) -> bool:
        """Strictly read-only sync of one Desk memory file into the sidecar FTS5 index."""
        db_path = self.db_path_for(company_id)
        with _index_lock(db_path):
            try:
                conn = self._open_conn(db_path)
                try:
                    return self._sync_file_locked(
                        conn, company_id, principal_id, desk_root, relpath
                    )
                finally:
                    conn.close()
            except sqlite3.DatabaseError as exc:
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "memory_fts_corrupt_rebuilding",
                    op="sync_file",
                    company_id=company_id,
                    principal_id=principal_id,
                    relpath=relpath,
                    error=str(exc),
                )
                self._delete_sidecar_files(db_path)
                conn = self._open_conn(db_path)
                try:
                    self._rebuild_agent_locked(
                        conn, company_id, principal_id, desk_root
                    )
                    return True
                finally:
                    conn.close()

    def remove_file(
        self,
        company_id: str,
        principal_id: str,
        relpath: str,
    ) -> None:
        """Remove one deleted Desk memory file from the sidecar FTS5 index."""
        db_path = self.db_path_for(company_id)
        if not db_path.exists():
            return
        with _index_lock(db_path):
            try:
                conn = self._open_conn(db_path)
                try:
                    self._remove_file_locked(conn, company_id, principal_id, relpath)
                finally:
                    conn.close()
            except sqlite3.DatabaseError as exc:
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "memory_fts_corrupt_deleted",
                    op="remove_file",
                    company_id=company_id,
                    principal_id=principal_id,
                    relpath=relpath,
                    error=str(exc),
                )
                self._delete_sidecar_files(db_path)

    def rebuild_agent_index(
        self,
        company_id: str,
        principal_id: str,
        desk_root: Path,
    ) -> int:
        """Rebuild all sidecar FTS5 rows for one agent strictly from {MEMORY.md, memory/}."""
        db_path = self.db_path_for(company_id)
        with _index_lock(db_path):
            try:
                conn = self._open_conn(db_path)
                try:
                    return self._rebuild_agent_locked(
                        conn, company_id, principal_id, desk_root
                    )
                finally:
                    conn.close()
            except sqlite3.DatabaseError as exc:
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "memory_fts_corrupt_rebuilding",
                    op="rebuild_agent_index",
                    company_id=company_id,
                    principal_id=principal_id,
                    error=str(exc),
                )
                self._delete_sidecar_files(db_path)
                conn = self._open_conn(db_path)
                try:
                    return self._rebuild_agent_locked(
                        conn, company_id, principal_id, desk_root
                    )
                finally:
                    conn.close()

    def _run_match_query(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str,
        principal_id: str,
        match_expr: str,
        prefix: str,
        limit: int,
        offset: int = 0,
        excluded_paths: frozenset[str] = frozenset(),
        deadline_monotonic: float | None = None,
    ) -> list[dict[str, Any]]:
        clauses = [
            "memory_fts MATCH ?",
            "memory_fts.company_id = ?",
            "memory_fts.principal_id = ?",
        ]
        params: list[Any] = [match_expr, company_id, principal_id]
        if prefix:
            clauses.append("memory_fts.path LIKE ? ESCAPE '\\'")
            params.append(f"{_escape_like_prefix(prefix)}%")
        excluded_mem = sorted(
            p for p in excluded_paths if p and not p.startswith(".harness/")
        )
        if excluded_mem and len(excluded_mem) <= 500:
            placeholders = ",".join("?" for _ in excluded_mem)
            clauses.append(f"memory_fts.path NOT IN ({placeholders})")
            params.extend(excluded_mem)
        params.extend([limit, max(0, int(offset))])
        sql = f"""
            SELECT memory_fts.path AS path,
                   memory_fts.line_start AS line_start,
                   memory_fts.line_end AS line_end,
                   snippet(memory_fts, 7, '[', ']', '...', 24) AS snippet,
                   bm25(memory_fts, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 2.0, 1.0) AS rank,
                   COALESCE(f.mtime_ns, 0) AS updated_at_ns
              FROM memory_fts
              LEFT JOIN memory_fts_file f
                ON f.company_id = memory_fts.company_id
               AND f.principal_id = memory_fts.principal_id
               AND f.path = memory_fts.path
             WHERE {" AND ".join(clauses)}
             ORDER BY rank ASC, memory_fts.path ASC, memory_fts.line_start ASC
             LIMIT ? OFFSET ?
        """
        deadline = (
            deadline_monotonic
            if deadline_monotonic is not None
            else (monotonic() + SEARCH_EXECUTION_DEADLINE_SECONDS)
        )
        if monotonic() >= deadline:
            raise DomainRefused("desk.search query execution deadline exceeded")

        def _progress_check() -> int:
            return 1 if monotonic() >= deadline else 0

        conn.set_progress_handler(_progress_check, 1000)
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc).lower():
                raise DomainRefused(
                    "desk.search query execution deadline exceeded"
                ) from exc
            raise
        finally:
            conn.set_progress_handler(None, 0)
        return [
            {
                "path": str(r["path"]),
                "line_start": int(r["line_start"]),
                "line_end": int(r["line_end"]),
                "snippet": str(r["snippet"] or ""),
                "rank": float(r["rank"]),
                "updated_at_ns": int(r["updated_at_ns"]),
            }
            for r in rows
        ]

    def search(
        self,
        company_id: str,
        principal_id: str,
        desk_root: Path,
        query: str,
        *,
        prefix: str = "",
        limit: int = 10,
        timeout_seconds: float = SEARCH_EXECUTION_DEADLINE_SECONDS,
        excluded_paths: frozenset[str] = frozenset(),
        filter_restricted_daily: bool = False,
        restricted_daily_refs: frozenset[str] = frozenset(),
        restricted_daily_thread_keys: frozenset[str] = frozenset(),
        allowed_daily_thread_key: str | None = None,
    ) -> dict[str, Any]:
        """Reconcile Desk drift and run BM25 FTS5 search scoped strictly to (company_id, principal_id) and audience."""
        if not isinstance(query, str):
            raise DomainRefused("desk.search query must be a string")
        if len(query.encode("utf-8")) > SEARCH_QUERY_MAX_BYTES:
            raise DomainRefused(
                f"desk.search query exceeds {SEARCH_QUERY_MAX_BYTES}-byte limit"
            )
        if not isinstance(prefix, str):
            raise DomainRefused("desk.search prefix must be a string")
        clean_prefix = prefix.strip()
        if len(clean_prefix.encode("utf-8")) > SEARCH_PREFIX_MAX_BYTES:
            raise DomainRefused(
                f"desk.search prefix exceeds {SEARCH_PREFIX_MAX_BYTES}-byte limit"
            )
        if clean_prefix and (
            "\x00" in clean_prefix
            or "\\" in clean_prefix
            or clean_prefix.startswith("/")
            or ".." in clean_prefix.split("/")
        ):
            raise DomainRefused(f"Invalid desk.search prefix: {prefix!r}")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= desk_fs.SEARCH_MAX_LIMIT)
        ):
            raise DomainRefused(
                f"desk.search limit must be an integer between 1 and {desk_fs.SEARCH_MAX_LIMIT}"
            )

        db_path = self.db_path_for(company_id)
        tokens = _extract_fts5_tokens(query)
        and_expr = sanitize_fts5_query(query, operator="AND")
        daily_filtering = bool(
            filter_restricted_daily
            or restricted_daily_refs
            or restricted_daily_thread_keys
        )
        filtering_active = bool(excluded_paths or daily_filtering)
        page_size = min(200, max(limit * 4, 32)) if filtering_active else limit
        daily_cache: dict[str, str] = {}

        def _is_match_allowed(item_match: Mapping[str, Any]) -> bool:
            rel = str(item_match.get("path") or "")
            if rel in excluded_paths:
                return False
            if daily_filtering and rel.startswith("memory/") and rel.count("/") == 1:
                text = daily_cache.get(rel)
                if text is None:
                    try:
                        text = desk_fs.read_text_strict(
                            desk_root, desk_root / rel, label=rel
                        )
                    except (DomainRefused, OSError):
                        return False
                    daily_cache[rel] = text
                if desk_fs.daily_log_line_range_is_restricted(
                    text,
                    line_start=int(item_match.get("line_start") or 1),
                    line_end=int(item_match.get("line_end") or 1),
                    restricted_resource_refs=restricted_daily_refs,
                    restricted_thread_keys=restricted_daily_thread_keys,
                    allowed_thread_key=allowed_daily_thread_key,
                ):
                    return False
            return True

        def _collect_matches(
            conn: sqlite3.Connection,
            match_expr: str,
            *,
            seen: set[tuple[str, int, int]],
            target_count: int,
            deadline: float,
        ) -> list[dict[str, Any]]:
            collected: list[dict[str, Any]] = []
            offset = 0
            while len(collected) < target_count:
                page = self._run_match_query(
                    conn,
                    company_id=company_id,
                    principal_id=principal_id,
                    match_expr=match_expr,
                    prefix=clean_prefix,
                    limit=page_size,
                    offset=offset,
                    excluded_paths=excluded_paths,
                    deadline_monotonic=deadline,
                )
                for item in page:
                    if not _is_match_allowed(item):
                        continue
                    key = (item["path"], item["line_start"], item["line_end"])
                    if key not in seen:
                        seen.add(key)
                        collected.append(item)
                        if len(collected) >= target_count:
                            break
                if len(page) < page_size or not filtering_active:
                    break
                offset += len(page)
            return collected

        def _execute(conn: sqlite3.Connection) -> dict[str, Any]:
            indexed_files = self._reconcile_drift_locked(
                conn, company_id, principal_id, desk_root
            )
            if not and_expr:
                return {"matches": [], "indexed_files": indexed_files}
            deadline = monotonic() + max(0.0, float(timeout_seconds))
            seen: set[tuple[str, int, int]] = set()
            matches = _collect_matches(
                conn,
                and_expr,
                seen=seen,
                target_count=limit,
                deadline=deadline,
            )
            if len(matches) < limit and len(tokens) > 1:
                or_expr = sanitize_fts5_query(query, operator="OR")
                if or_expr and or_expr != and_expr:
                    matches.extend(
                        _collect_matches(
                            conn,
                            or_expr,
                            seen=seen,
                            target_count=limit - len(matches),
                            deadline=deadline,
                        )
                    )
            return {"matches": matches, "indexed_files": indexed_files}

        with _index_lock(db_path):
            try:
                conn = self._open_conn(db_path)
                try:
                    return _execute(conn)
                finally:
                    conn.close()
            except sqlite3.DatabaseError as exc:
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "memory_fts_corrupt_rebuilding",
                    op="search",
                    company_id=company_id,
                    principal_id=principal_id,
                    error=str(exc),
                )
                self._delete_sidecar_files(db_path)
                conn = self._open_conn(db_path)
                try:
                    self._rebuild_agent_locked(
                        conn, company_id, principal_id, desk_root
                    )
                    return _execute(conn)
                finally:
                    conn.close()


def collect_channel_visibility_scope(
    conn: sqlite3.Connection, company_id: str
) -> tuple[list[str], list[str], list[str]]:
    """Return (company_thread_keys, restricted_thread_keys, restricted_resource_refs) for a company."""
    rows = conn.execute(
        "SELECT channel_id, visibility FROM channel WHERE company_id = ?",
        (company_id,),
    ).fetchall()
    allowed_keys: set[str] = set()
    restricted_keys: set[str] = set()
    restricted_refs: set[str] = set()
    for row in rows:
        ch_id = str(row["channel_id"] or "").strip()
        if not ch_id:
            continue
        ref = f"channel:{ch_id}"
        tk = desk_fs.derive_thread_key(
            topic="message:posted",
            resource_ref=ref,
            payload={},
            run_id="scope",
        )
        vis = str(row["visibility"] or "members").strip()
        if vis == "company":
            allowed_keys.add(tk)
        else:
            restricted_keys.add(tk)
            restricted_refs.add(ref)
    return sorted(allowed_keys), sorted(restricted_keys), sorted(restricted_refs)


def resolve_item_channel_scope(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    topic: str,
    resource_ref: str,
    payload: Mapping[str, Any] | None,
    bundled_events: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, str | None, str | None]:
    """Resolve an item's effective channel audience: ('members'|'company'|'internal', thread_key, channel_ref)."""
    rows = conn.execute(
        "SELECT channel_id, visibility FROM channel WHERE company_id = ?",
        (company_id,),
    ).fetchall()
    by_tk: dict[str, tuple[str, str]] = {}
    by_ref: dict[str, tuple[str, str]] = {}
    for row in rows:
        ch_id = str(row["channel_id"] or "").strip()
        if not ch_id:
            continue
        ref = f"channel:{ch_id}"
        vis = str(row["visibility"] or "members").strip()
        tk = desk_fs.derive_thread_key(
            topic="message:posted",
            resource_ref=ref,
            payload={},
            run_id="scope",
        )
        by_tk[tk] = (vis, ref)
        by_ref[ref] = (vis, tk)

    candidates: list[tuple[str, str, Mapping[str, Any] | None]] = [
        (topic, resource_ref, payload)
    ]
    for ev in bundled_events:
        if isinstance(ev, Mapping):
            ev_pl = ev.get("payload")
            candidates.append(
                (
                    str(ev.get("topic") or ""),
                    str(ev.get("resource_ref") or ""),
                    ev_pl if isinstance(ev_pl, Mapping) else None,
                )
            )

    matched_company: tuple[str, str] | None = None
    for c_topic, c_ref, c_payload in candidates:
        tk = session_batch_thread_key(
            topic=c_topic, resource_ref=c_ref, payload=c_payload
        )
        if tk and tk in by_tk:
            vis, ref = by_tk[tk]
            if vis != "company":
                return "members", tk, ref
            if matched_company is None:
                matched_company = (tk, ref)
        elif c_ref in by_ref:
            vis, ref_tk = by_ref[c_ref]
            if vis != "company":
                return "members", ref_tk, c_ref
            if matched_company is None:
                matched_company = (ref_tk, c_ref)
        elif tk and tk.startswith("ch_"):
            # Fail-closed: unknown or deleted channel thread key is never treated as company-wide.
            return "members", tk, c_ref if c_ref.startswith("channel:") else None
        elif c_ref.startswith("channel:"):
            unknown_tk = desk_fs.derive_thread_key(
                topic="message:posted",
                resource_ref=c_ref,
                payload={},
                run_id="scope",
            )
            return "members", unknown_tk, c_ref

    if matched_company is not None:
        return "company", matched_company[0], matched_company[1]
    return "internal", None, None


def format_shift_episode(
    item: InboxItem,
    outcome: RunOutcome,
    *,
    occurred_at_ns: int,
    restricted_scope_thread_key: str | None = None,
) -> tuple[str, str]:
    """Return (utc_date_iso, markdown_entry) for one completed/terminal shift at zero LLM cost."""
    dt = datetime.datetime.fromtimestamp(
        occurred_at_ns / 1_000_000_000, tz=datetime.timezone.utc
    )
    utc_date = dt.strftime("%Y-%m-%d")
    utc_time = dt.strftime("%H:%M:%SZ")

    resource = item.resource_ref or "company"
    if restricted_scope_thread_key:
        outcome_line = "(omitted: members-only channel shift; retained in channel session transcript)"
        scope_meta = f" · Scope: members-only · Origin: `{restricted_scope_thread_key}`"
    else:
        raw_text = (outcome.final_text or "").strip()
        if raw_text:
            collapsed = " ".join(raw_text.split())
            outcome_line = collapsed[:600]
        else:
            outcome_line = "(no text output)"
        scope_meta = ""

    entry = (
        f"## [{utc_time}] {item.topic} (run:{item.run_id}, status:{outcome.status})\n"
        f"- Event: `{item.event_id}` · Correlation: `{item.correlation_id}` · Resource: `{resource}`{scope_meta}\n"
        f"- Tool calls: {int(outcome.tool_calls_made)} · "
        f"Tokens: in={int(outcome.input_tokens)}/cached={int(outcome.cached_input_tokens)}/out={int(outcome.output_tokens)} · "
        f"Cost: {int(outcome.cost_minor)} {outcome.currency}\n"
        f"- Outcome: {outcome_line}\n"
    )
    return utc_date, entry


def append_shift_episode(
    *,
    desk_root: Path,
    item: InboxItem,
    outcome: RunOutcome,
    vault: CompanyVault,
    occurred_at_ns: int | None = None,
    restricted_scope_thread_key: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Scrub and append a deterministic $0 shift episode to memory/YYYY-MM-DD.md (without FTS5 sync)."""
    ts = occurred_at_ns if occurred_at_ns is not None else time_ns()
    utc_date, raw_entry = format_shift_episode(
        item,
        outcome,
        occurred_at_ns=ts,
        restricted_scope_thread_key=restricted_scope_thread_key,
    )
    scrubbed_entry = vault.scrub_text(desk_fs.strip_invisible_control_chars(raw_entry))
    relpath = f"memory/{utc_date}.md"
    result = desk_fs.append_private_file(desk_root, relpath, scrubbed_entry)
    if restricted_scope_thread_key:
        desk_fs.record_redacted_history_path(desk_root, relpath)
    return relpath, result


def record_shift_episode(
    *,
    store_dir: Path,
    company_id: str,
    agent_id: str,
    desk_root: Path,
    item: InboxItem,
    outcome: RunOutcome,
    vault: CompanyVault,
    occurred_at_ns: int | None = None,
    index_store: MemoryIndexStore | None = None,
) -> dict[str, Any]:
    """Scrub and append a deterministic $0 shift episode to memory/YYYY-MM-DD.md and best-effort sync FTS5."""
    relpath, result = append_shift_episode(
        desk_root=desk_root,
        item=item,
        outcome=outcome,
        vault=vault,
        occurred_at_ns=occurred_at_ns,
    )
    store = index_store or MemoryIndexStore(store_dir)
    try:
        store.sync_file(company_id, agent_id, desk_root, relpath)
    except Exception as exc:  # noqa: BLE001
        log_scrubbed(
            _LOGGER,
            logging.WARNING,
            "shift_episode_fts_sync_failed",
            company_id=company_id,
            agent_id=agent_id,
            relpath=relpath,
            error=str(exc),
        )
    return result


__all__ = [
    "CHUNK_LINES",
    "CHUNK_OVERLAP",
    "CHUNK_STRIDE",
    "SEARCH_EXECUTION_DEADLINE_SECONDS",
    "SEARCH_MAX_TERMS",
    "SEARCH_PREFIX_MAX_BYTES",
    "SEARCH_QUERY_MAX_BYTES",
    "MemoryIndexStore",
    "append_shift_episode",
    "chunk_markdown_lines",
    "collect_channel_visibility_scope",
    "format_shift_episode",
    "record_shift_episode",
    "resolve_item_channel_scope",
    "sanitize_fts5_query",
]
