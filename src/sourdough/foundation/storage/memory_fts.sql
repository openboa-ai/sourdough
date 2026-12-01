-- Rebuildable sidecar FTS5 schema for per-company operational Desk memory search.
-- Stored strictly outside company.sqlite at <store_dir>/.sourdough-indexes/<company_id>/memory_fts.sqlite.

CREATE TABLE IF NOT EXISTS memory_fts_file (
    company_id   TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    path         TEXT NOT NULL,
    sha256       TEXT NOT NULL,
    mtime_ns     INTEGER NOT NULL,
    bytes        INTEGER NOT NULL,
    PRIMARY KEY (company_id, principal_id, path)
) STRICT;

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    company_id   UNINDEXED,
    principal_id UNINDEXED,
    path         UNINDEXED,
    chunk_index  UNINDEXED,
    line_start   UNINDEXED,
    line_end     UNINDEXED,
    title,
    content,
    tokenize = 'porter unicode61'
);
