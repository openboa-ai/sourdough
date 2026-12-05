# Bounds, Transactions & I/O Isolation Specification (Wave 3)

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Shift Execution Protocol](../shift-protocol.md) · [Connector Design](../connector-design.md) · [Code Standards](../code-standards.md)

---

## 1. Intent & Scope

This specification defines the memory-bound, transaction-hygiene, storage-bound, subprocess-timeout, and control-loop resilience invariants for Wave 3 (`REQ-REF-09`..`REQ-REF-12`):

- `REQ-REF-09` (**Streaming Byte Caps, Bounded Ingress & Async DNS Hygiene**): Enforce incremental streaming byte caps on `PinnedSsrfHttpClient`, `_HttpDockerApi.exec_start`, `LlmProxyService` streaming SSE responses, and all `:8000`/`:8080` HTTP request bodies; offload default DNS resolution to a worker thread; and serve RFC 9457 `application/problem+json` consistently across all Starlette 404/405/500 responses.
- `REQ-REF-10` (**Zero External/Git I/O Inside DB Transactions & Safe UoW/Timer/Publish Coordination**): Prevent connection leaks on `SqlUnitOfWork.__enter__` failure, use `BEGIN DEFERRED` for SQLite reads, move Git I/O strictly outside SQLite transactions in `WorkBoardService.update_item()` and `build_wake_context_md()`, eliminate retired/paused timer head-of-line starvation, retry post-merge `WorkItem` CAS updates idempotently in `PublishCoordinator`, and share `repo_write_lock` across `GitHubRepoStore` and `/v1/git/repo.git`.
- `REQ-REF-11` (**Bounded Storage Queries & SQLite/PostgreSQL Dialect Parity**): Add explicit `.limit()` caps to all multi-row storage selects, bound `work_relations` cycle DFS, eliminate full-table Python filtering in `query_open_elicitations`, `SqlCollabStore.get_work_execution_stats`, and `SqlLedgerStore._validate_entries`, fix the `upsert_subscription` dialect precedence bug, and enforce atomic SQL guards (`WHERE status = 'pending'`, `WHERE state = 'queued'`, savepoint-safe `IntegrityError` handling, and `ON CONFLICT DO NOTHING`).
- `REQ-REF-12` (**Subprocess Timeouts, Bounded In-Memory State, Corrupt-JSONL Tolerance & Control-Loop Backoff**): Require explicit `timeout=` on every `subprocess.run` / `subprocess.check_output` call in `src/sourdough/`, bound in-memory maps/sets/subscribers (`HealthWatchdog`, `_SlidingSourceLimiter`, `SessionLifecycleTracker`, `AdminEventHub`), move disk hydration outside `SessionLifecycleTracker._lock`, tolerate crash-truncated trailing JSONL lines in `JsonlSessionStore`, and replace silent `contextlib.suppress(Exception)` in control/event loops with structured logging and bounded exponential backoff.

---

## 2. Authoritative Boundaries & Contracts

### 2.1 Streaming Byte Caps & Bounded HTTP Ingress (`REQ-REF-09`)
- `PinnedSsrfHttpClient.request()` MUST offload default DNS resolution via `asyncio.to_thread()` and MUST read response bodies incrementally via `client.stream(...)` + `aiter_bytes()`, stopping once `policy.max_response_bytes` bytes have been accumulated.
- `_HttpDockerApi.exec_start()` MUST stream `/exec/{id}/start` incrementally via `client.stream("POST", ...)` with a bounded `max_output_bytes` ceiling (default `4 MiB`) rather than calling unbounded `resp.content`, and `demux_docker_stream()` MUST strip the 8-byte Docker frame header and preserve stream routing even when output is truncated mid-frame.
- `LlmProxyService` MUST enforce a bounded request body cap (`MAX_LLM_BODY_BYTES = 16 MiB`), MUST cap non-streaming upstream reads at `MAX_LLM_BODY_BYTES`, MUST close `httpx.AsyncClient` and `resp` even if `client.send()` raises (`BaseException`) or usage recording fails, and MUST bound response-side usage capture (`MAX_LLM_USAGE_CAPTURE_BYTES = 576 KiB`: `64 KiB` head + `512 KiB` rolling tail, inserting a separator byte only when bytes were actually dropped) rather than retaining full multi-megabyte SSE streams in RAM.
- All `:8000` and `:8080` request body reads (`actions.py`, `git.py`, `llm.py`, `admin.py`, `admin_audit.py`, `admin_connectors.py`, `admin_production.py`) MUST read through a shared streaming byte-cap helper (`runtime/proxy/body.py`: `read_bounded_body` / `read_json_object`) that enforces both a `Content-Length` pre-check and an incremental chunk byte counter, rejecting oversized payloads with `422 ValidationFailedError` before buffering unbounded bytes.
- Both `create_sandbox_proxy_app()` and `create_admin_ingress_app()` MUST register Starlette `exception_handlers` (covering `SourdoughError`, `StarletteHTTPException`, and unhandled `Exception`) returning RFC 9457 `application/problem+json` for HTTP 404/405/4xx/500 responses without leaking tracebacks.

### 2.2 Transaction Hygiene, Timer Fairness, Publish Idempotency & Repo Lock (`REQ-REF-10`)
- `SqlUnitOfWork.__enter__()` MUST close its acquired DB connection if `BEGIN` raises and MUST open SQLite read-only units of work with explicit `BEGIN DEFERRED`.
- `WorkBoardService.update_item()` MUST NOT invoke `RepoStore.list_branches()` inside `self._state.begin_write()`; branch state needed for transition guards MUST be collected outside the write transaction.
- `build_wake_context_md()` MUST collect all database rows inside `state.begin_read()`, exit the read transaction, and only then invoke `RepoStore.diff()` / `read_file()` to render deliverable diffs and `MEMORY.md` snapshots.
- `SqlSchedulerStore.list_due_timers()` MUST join `agents` (`agents.status = 'active'`) and support excluding paused agent IDs at query time so retired or paused agents NEVER cause head-of-line starvation of active timers. `TimerScheduler.tick()` MUST isolate per-timer `publish()` errors (logging a structured warning and continuing to process remaining due timers).
- `PublishCoordinator.publish()` MUST handle `VersionConflictError` on `complete_work=True` after `RepoStore.publish_change()` succeeds by re-reading the target `WorkItemRecord` and retrying the transition to `done` (bounded to 3 attempts), and MUST log publish event emission failures via `structlog` rather than swallowing them silently.
- `GitHubRepoStore` MUST expose `repo_write_lock` backed by its underlying local bare mirror (`self._mirror.repo_write_lock`), and `server.py` MUST wire `getattr(repo, "repo_write_lock", None)` into `SandboxProxyDeps`.

### 2.3 Bounded Storage Queries & Dialect Parity (`REQ-REF-11`)
- Every multi-row `sa.select(...)` in `foundation/storage/stores_*.py` MUST include an explicit `.limit(...)` bound (capped at `<= 5000`).
- `add_work_relation()` MUST bound cycle-detection traversal (`MAX_DAG_NODES = 1000`, `MAX_DAG_DEPTH = 64`), raising `PreconditionFailedError` if bounds are exceeded.
- `query_open_elicitations()` MUST filter unresolved elicitations in SQL via a `NOT EXISTS` subquery on reply entries and `.limit(500)` rather than loading full historical elicitation rows into Python.
- `SqlCollabStore.get_work_execution_stats()` MUST aggregate usage via SQL `JOIN` on `shifts.work_id` and fetch the latest shift with `ORDER BY started_at_ns DESC LIMIT 1` rather than building an unbounded Python `IN (...)` list.
- `SqlLedgerStore._validate_entries()` MUST query only the referenced `account_id`s (`account_id.in_(needed_ids)`) rather than scanning all accounts.
- Dialect & atomic SQL parity:
  - `SqlSchedulerStore.upsert_subscription()` MUST compute SQLite integer vs. PostgreSQL boolean correctly (`(1 if sub.enabled else 0) if dialect == "sqlite" else bool(sub.enabled)`).
  - `SqlLedgerStore.transition_pending_transaction()` MUST include `.where(ledger_transactions_table.c.status == "pending")` and raise `PreconditionFailedError` when `rowcount == 0`.
  - `SqlAgentStore.insert()` MUST wrap `IntegrityError`-checked inserts inside `self._conn.begin_nested()` so PostgreSQL transactions are never aborted; `SqlPolicyStore.upsert_policy()` MUST guard `UPDATE` with `.where(version == existing.version)`; `SqlSchedulerStore.claim_next_batch()` MUST guard inbox updates with `.where(state == "queued")` and retain only rows where `rowcount > 0`.
  - Idempotent insert paths (`enqueue_inbox_idempotent`, `add_work_relation`, `prepare_outbox`) MUST use dialect-aware `ON CONFLICT DO NOTHING` (`sqlite_insert` / `pg_insert`) before reading back the winning row.

### 2.4 Subprocess Timeouts, Bounded Memory, Corrupt-JSONL & Loop Backoff (`REQ-REF-12`)
- Every `subprocess.run()` and `subprocess.check_output()` call in `src/sourdough/` MUST specify an explicit positive `timeout=` argument.
- `HealthWatchdog._emitted_keys` MUST be a bounded LRU/FIFO structure (`max_entries = 2048`) and MUST record a dedupe key only AFTER `transport.publish()` succeeds; publish and repo-branch failures MUST be logged via `structlog`.
- `_SlidingSourceLimiter` in `company/events/router.py` MUST prune expired windows and cap tracked sources (`max_sources = 1024`); escalation publish failures MUST be logged via `structlog`.
- `SessionLifecycleTracker` in `company/context_vm.py` MUST perform `JsonlSessionStore.read_recent()` disk I/O strictly outside `self._lock` and MUST enforce LRU bounds across all tracked scope maps (`_hydrated`, `_seen_scopes`, `_closed_work_scopes`, `_rollover_pending`, `_tainted`) on hydration, outcome recording, and work closure.
- `AdminEventHub.subscribe()` MUST eagerly check and reserve subscriber capacity (`max_subscribers = 64` default) BEFORE `handle_sse_stream()` starts HTTP streaming, returning `409 Conflict` (`application/problem+json`) when the ceiling is reached.
- `JsonlSessionStore._read_file()` MUST tolerate a crash-truncated or malformed JSONL line (decoding UTF-8 with replacement, logging a warning, and skipping the corrupt line) rather than crashing `read_recent()` or `read_shift()`.
- Control/event background loops (`ControlPlaneOrchestrator.run()`, `SqlEventTransport.pull_consume()`, `NatsJetStreamTransport.pull_consume()`) MUST log errors via `structlog` and apply bounded exponential backoff on consecutive failures (resetting on success; `SqlEventTransport` waits on stop signal rather than incoming-event wakeups during error backoff, and `NatsJetStreamTransport` treats `nats.errors.TimeoutError` idle fetch timeouts as normal idle polls), never spinning tightly or silently terminating consumer tasks.

---

## 3. Prohibited Behavior

- MUST NOT buffer unbounded HTTP request or response payloads in RAM on `:8000`, `:8080`, `PinnedSsrfHttpClient`, `HttpDockerClient`, or `LlmProxyService`.
- MUST NOT execute `RepoStore` Git subprocesses while holding a SQLite `begin_write()` or `begin_read()` transaction.
- MUST NOT invoke `subprocess.run()` or `subprocess.check_output()` without `timeout=`.
- MUST NOT grow unbounded per-process sets/dicts/subscriber registries or swallow background loop errors silently without logging and backoff.

---

## 4. Verification & Acceptance Oracles

| Requirement | Acceptance Oracle | Suite |
|---|---|---|
| `REQ-REF-09` | Streaming response exceeding `max_response_bytes` stops early without reading full stream; `HttpDockerClient.exec_start` caps runaway output and demuxes truncated frames cleanly; `LlmProxyService` closes client on send error & bounds SSE usage buffer without corrupting 64–576 KiB bodies; oversized `:8000`/`:8080` bodies (with or without `Content-Length`) return `422`; 404/405/500 routes return `application/problem+json`. | `tests/unit/test_wave3_bounds_and_transactions.py` |
| `REQ-REF-10` | `SqlUnitOfWork.__enter__` closes conn when `BEGIN` fails and uses `BEGIN DEFERRED` for SQLite reads; `WorkBoardService.update_item` and `build_wake_context_md` perform zero `RepoStore` calls while inside DB UoW; retired/paused timers do not starve active agents' due timers; `PublishCoordinator` retries CAS version conflict after merge; `GitHubRepoStore` exposes mirror `repo_write_lock`. | `tests/unit/test_wave3_bounds_and_transactions.py` |
| `REQ-REF-11` | `query_open_elicitations` excludes replied elicitations in SQL; `SqlCollabStore.get_work_execution_stats` aggregates via SQL join; `transition_pending_transaction` fails closed if already posted/voided; `upsert_subscription` binds boolean properly on non-SQLite; `add_work_relation` enforces cycle & DAG bounds; `SqlAgentStore.insert` uses savepoint recovery. | `tests/unit/test_wave3_bounds_and_transactions.py`, `tests/contracts/test_state_store_contract.py` |
| `REQ-REF-12` | `HealthWatchdog` only records dedupe key after publish succeeds & bounds `_emitted_keys`; `_SlidingSourceLimiter` bounds source keys; `SessionLifecycleTracker` bounds tracking maps across all mutation paths & keeps disk I/O unlocked; `GET /v1/admin/events/stream` returns HTTP `409 application/problem+json` beyond `max_subscribers`; `JsonlSessionStore` skips truncated trailing line cleanly; `SqlEventTransport`/`NatsJetStreamTransport` loops survive handler errors with backoff; zero `subprocess.run` missing `timeout=`. | `tests/unit/test_wave3_bounds_and_transactions.py`, `tests/unit/test_architecture.py` |
