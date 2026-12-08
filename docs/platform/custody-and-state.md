# Custody & State (3-SSOT Architecture)

**Purpose:** Eliminate dual-master state drift by assigning every institutional fact to exactly one durable Single Source of Truth (SSOT) that survives container destruction, process crashes, and model upgrades.

---

## 1. Strict Three-SSOT Partition

| SSOT | Physical Location | Authoritative Ownership | Prohibited Contents |
|---|---|---|---|
| **SSOT 1 · Core Database (`StateStore`)** | `<data_dir>/company.sqlite` (WAL default) or PostgreSQL | **20 core tables:** agents, policies & bindings, subscriptions, timers, inbox, shifts, work graph, connectors & outbox, immutable audit log, double-entry General Ledger, usage records, board state, and artifact metadata (`artifacts`, backed by content-addressed `0o600` blobs in `<data_dir>/artifacts/<sha256[:2]>/<sha256>`). | Raw secrets, file contents/Git mirrors, high-frequency OTel traces, or vertical domain tables. |
| **SSOT 2 · Single Company Repo (`RepoStore`)** | `<data_dir>/repo.git` (`LocalGitRepoStore` default) or `GitHubRepoStore` | **All company and employee files:** `CHARTER.md`, root `AGENTS.md`, `.agents/skills/`, `company/**`, `.sourdough/{checks,protected_paths}.json`, and per-employee `agents/<id>/{AGENTS.md, MEMORY.md, memory/, .agents/skills/}`. | Raw credentials, live DB mirrors (`team.yaml` after Day-0 bootstrap), or Plane 1 harness logs. |
| **SSOT 3 · Harness State (`AgentStateDir`)** | `<data_dir>/state/agents/<id>/` (Plane 1 only) | Raw shift JSONL transcripts, offloaded execution logs, durable Context VM `scope_state.json`, and memory consolidation cursors. | Authoritative company policies, ledger entries, or shared deliverables. |

*(Non-secret runtime configuration lives in `<data_dir>/config.json` with SHA-256 `base_hash` CAS and `(mtime_ns, size)` zero-I/O steady-state caching; emergency pause state lives in `<data_dir>/state/pause_state.json` so `Operational Pause` remains operable even if the database is contended; transient `0o600` OAuth 2.1 PKCE flows live in `<data_dir>/state/oauth_pkce/` and are excluded from SQLite, `SecretStore`, and portable export (`company/admin/bootstrap.py`); transport-private SQL queue tables live separately in `<data_dir>/events.sqlite`.)*

---

## 2. Single-Writer Durability & Transaction Discipline

- **Single-Writer Lock (`foundation/storage/writer_lease.py`):** Plane 1 acquires an exclusive POSIX `flock` (`WriterLease`) over `<data_dir>` at startup so two Control Plane processes can never corrupt a shared local company directory.
- **Bounded-Context `UnitOfWork` (`foundation/contracts/state.py`):** Write transactions use SQLite `BEGIN IMMEDIATE` (or PostgreSQL transactional isolation); read transactions use `BEGIN DEFERRED` / `READ ONLY`. All external network, sandbox, Git, connector, and model I/O MUST execute strictly **outside** open write transactions.
- **Database Migrations:** Managed exclusively via Alembic (`foundation/storage/alembic/versions/0001..0009`), automatically applied on startup before serving traffic.

---

## 3. Single-Repo Git Custody & Native `pre-receive` Gate

Employees use plain standard `git` CLI inside Plane 2 pointing strictly to Plane 1's Git Smart HTTP proxy (`:8000 /v1/git/repo.git/*`):

- **Zero Direct Remote Access:** Plane 2 never receives GitHub tokens or direct internet access to `github.com`.
- **Native `pre-receive` Enforcement (`runtime/repos/pre_receive.py`):** Every push executes inside `repo_write_lock`:
  - `git push origin main` succeeds **only** when 100% of changed files fall under the authenticated employee's own `agents/<id>/**` directory and pass `MEMORY.md` size (`<= 200 lines / 16 KiB`), anti-wipeout (`<= 50%` deletion), and secret-scrubbing checks.
  - Direct pushes to `main` touching shared paths, sibling `agents/<other>/**` paths, or `--force` pushes are rejected (`403`).
  - Shared changes MUST be pushed to `work/<id>/<slug>` branches and merged through `company.publish`.
- **Swappable Port 2 Backends:** `LocalGitRepoStore` (default, zero external dependency) and `GitHubRepoStore` (`runtime/repos/github.py`, implemented directly over core `httpx` with upstream merge/propose push, Board `write_file()` + `rollback()` parity, and automatic local-mirror ref rollback on push failure).

## Related Pages

- [Schema & Config Reference](../reference/schema-and-config.md)
- [Deployment & Runbooks](../security/deployment-and-runbooks.md)
