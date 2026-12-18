# Borrow-vs-Build Stack, Module Blueprint & Cross-Protocol Seams

Sourdough invests custom engineering **exclusively in the unique domain-independent Company OS seam** (`company/` and its formal invariants) and borrows mature, minimal open-source standards everywhere near the floor (`TASTE.md`, `PRINCIPLES.md` #3 and #8). Every subsystem below is audited against the **Two Clocks** filter: slow durable truth lives in schemas, ports, and formal specs; fast-changing drivers stay thin and replaceable.

---

## 1. Ten-Subsystem Borrow-vs-Build Ledger

| # | Subsystem | Borrowed Floor Standard (Adopted OSS) | Unique Company OS Seam (Built in Core) | Explicit Non-Adoption Boundary |
|---|---|---|---|---|
| **1** | **Relational Storage & Migrations** | Python stdlib `sqlite3` (SQLite 3.45+ WAL, `STRICT`, `BEGIN IMMEDIATE`, `PRAGMA user_version`) | `platform/db.py` single-writer serialization + concurrent read-only WAL connection + declarative `schema.sql` (`15` tables) + append-only `audit_log` triggers | No ORM (avoids hidden queries, implicit caching, and SQLite batch-DDL friction); no external DB daemon required for single-node Sovereign Nodes. SQL stays confined to `platform/db.py` for clean future portability. |
| **2** | **Async Queue, Triggers & Living Rhythm** | `cronsim` (cron expressions) + Python `asyncio.Event` (`< 0.01ms` wakeup) | Lane-free partitioned priority queue directly on `work` (`partition_key`, `priority` + P1 slot reserve + aging, `available_at`, `lease_until`), `$0` air-gapped `Trigger` prechecks, and atomic `Signal-Before-Wait` routing | No external workflow/job daemon or broker: `Runs` are ephemeral sandboxes torn down to `$0` rather than replayed Python coroutines, and external job tables would break single-ACID guarantees with `owned_paths`, `budget_windows`, `external_signals`, and `0ms` Pause. |
| **3** | **Agent Harnesses & Sub-Agents** | Official `agent-client-protocol` Python SDK (`ACP`) + open `AGENTS.md` & `agentskills.io` standards + native CLI harnesses (`codex`, `claude`, `gemini`) | Open `HarnessRegistry` + thin `HarnessDriver` adapters (~100 LOC each) + `$0` `scripted` driver + lossless raw token tracking + declarative `harness_options` | No custom inner coding loop, no OS-level sub-agent orchestrator (`Sub-Agents` execute purely inside the `Run`'s `Sandbox`), and no rigid vendor enum in SQLite or `domain/`. |
| **4** | **MCP Server & Mediating MCP Client** | Official `mcp` Python SDK (`mcp.types`, `streamable_http_client(http_client=...)`, `ClientSession`) | Worker-plane 8-tool `POST /mcp` surface (mode-gated, `0ms` token revocation), dynamic `ext__*` connector mediation, **cryptographic `pinned_tools_sha256` drift detection**, and tool-description sanitization | No hand-rolled MCP HTTP/SSE protocol parser; unpinned MCP tool drift fails closed and emits a `critical` `Finding` rather than silently trusting upstream tool schema mutations. |
| **5** | **Sandbox & Compute Isolation** | OS/VM containment primitives: hardened OCI (`--read-only`, `--cap-drop=ALL`, `--internal`, `--network=none`), `sandbox-exec` / `bwrap` (non-prod) | Inverted `SandboxProvider` work-scoped lifecycle (`provision_sandbox` / `spawn_worker` / `hibernate_sandbox` / `destroy_sandbox`) + `resolve_guest_paths()` + fail-closed `ENV=production` policy + startup orphan reaping | No runtime-specific flags or `isinstance` checks in `company/` or `server.py`; no raw secret environment variables ever enter worker compute. |
| **6** | **Outbound Egress, LLM Proxy & Secrets** | `httpx` (`AsyncBaseTransport`), `genai-prices` (exact `Decimal` offline pricing snapshot), `cryptography` (AES-256-GCM), `gitleaks` (floor leak scan) | Shared DNS-pinned SSRF `httpx` transport, thin `LlmBudgetProxy` (`0ms` stream sever + integer `*_micros` budgeting + honest `unpriced_tokens` / `unknown_killed`), `OutboundGateway` (`read` retry vs write `unknown` + Query-First reconciliation), and drain-safe `SecretScrubber` | No hand-rolled model rate tables; no external multi-runtime LLM proxy daemon that would split ACID budget accounting or delay `0ms` Pause. |
| **7** | **Dual-Plane Git Workspaces & Verification** | Host `git` CLI (`shell=False`, explicit timeouts, `git update-ref` CAS, `git revert -m 1`) | Built-in `company.git` + `0..N` `attached_git` workspaces, zero-trust `O_NOFOLLOW` host-staged mirroring (never running host `git` on worker clones), `0..N` per-`Work` `Changesets`, 3-Tier `Verification Gate`, and per-`Changeset` 1-click `[Undo]` | No native C Git library bindings (reduces native memory attack surface) and no assumption that every `Work` produces a Git commit (`0`-diff ledger proofs and silent `no_op` are first-class). |
| **8** | **3-Plane Compounding Memory** | Git-native Markdown + optional derived SQLite `FTS5` lexical index (rebuilt strictly from Git) | `Company Memory` vs isolated `Agent Memory` vs lossless ledger, `<= 2 KiB` lazy directory index, Promotion Gate + hard active byte ceiling, Founder `resolution_note` Taste Anchor auto-mirror, and Sleep-Time GC CAS | No separate vector or graph database that introduces dual-store drift or operational overhead; Git and SQLite remain the sole authorities. |
| **9** | **Formal Specs, Testing & Observability** | `Quint` (TLA+ semantics, Rust simulator, ephemeral ITF export), `Hypothesis` (`@given` + `RuleBasedStateMachine`), `pytest`, `ruff`, `mypy --strict`, `OpenTelemetry` GenAI conventions (`gen_ai.*`, W3C `trace_id`/`span_id`) | 6 single-source Quint models (`specs/formal/*.qnt`), ephemeral live MBT replay (`tests/formal_mbt/`), AST architecture fitness suite, and payload-redacted causal tracing across `runs` and `audit_log` | No committed static trace fixtures that drift from specs; no unredacted prompt/response logging by default. |
| **10** | **Control Plane API, SSE, CLI & Webhooks** | `FastAPI`, `Uvicorn`, `Pydantic v2`, `sse-starlette` (`Last-Event-ID`), stdlib `argparse`, `openapi-typescript` (client codegen) | Split Control (`127.0.0.1` + `host.token`) vs Worker (`/mcp` + `/llm-proxy/*`) listeners, **raw-body HMAC-SHA256 + `±5m` timestamp replay + dual-secret rotation overlap** on `POST /api/v1/signals`, and thin REST CLI | No WebSockets for unidirectional server events; no SaaS login, billing, or multi-tenant middleware in Core. |

---

## 2. Canonical Directory & Module Blueprint

Core maintains a flat, readable 4-layer acyclic layout where every module owns one clear bounded responsibility (target `<= 350` LOC per file, zero God-files):

```text
sourdough/
├── specs/formal/                       # Layer A: 6 single-source Quint specs (zero static fixtures)
│   ├── work_queue.qnt                  # Unified Work queue, Signal HMAC & 4-step routing, Pause
│   ├── verification_gate.qnt           # Dual-plane Workspaces, Changesets, Audit, Proposals, Undo
│   ├── external_gateway.qnt            # Read vs Write, Query-First, MCP hash pin, Cross-month budget
│   ├── commons_quota.qnt               # Shared connector caps, P1 reserve, Peer post & Audit caps
│   ├── memory_lifecycle.qnt            # 3-Plane Memory isolation, Taste Anchor, Byte cap, GC CAS
│   └── runtime_containment.qnt         # Sandbox lifecycle, 0ms token revoke, Scrubber drain, Telemetry
├── src/sourdough/
│   ├── domain/                         # L0: 100% pure, zero I/O, zero wall-clock, zero os.environ
│   │   ├── ids.py                      # Canonical prefixed IDs (cmp_, agt_, wsp_, wrk_, run_, chg_, ...)
│   │   ├── clock.py                    # Canonical 27-char UTC ISO-8601 clock protocol + FakeClock
│   │   ├── errors.py                   # Typed error taxonomy -> HTTP / MCP error codes
│   │   ├── types.py                    # Frozen dataclasses & canonical state enums
│   │   ├── policy.py                   # Pure policy ceilings, path scopes, 4 Human Stops, risk rules
│   │   ├── scheduling.py               # Pure partitioned priority, P1 reserve, aging & lease math
│   │   └── ports.py                    # Three Swappable Ports: WorkerPort, SandboxProvider, SecretStore
│   ├── platform/                       # L1: Isolated I/O adapters & containment (all subprocess/sqlite3 here)
│   │   ├── db.py                       # SQLite 3.45+ WAL single-writer + read-only conn + user_version
│   │   ├── schema.sql                  # Authoritative 15 STRICT tables + indexes + append-only triggers
│   │   ├── git_cli.py                  # Host git CLI (shell=False, timeouts, CAS update-ref, revert)
│   │   ├── host_files.py               # O_NOFOLLOW mirror walker, path sanitizer, symlink/FIFO rejection
│   │   ├── secrets.py                  # LocalAesGcmSecretStore (vault.enc) + drain-safe SecretScrubber
│   │   ├── sandbox/                    # Inverted SandboxProvider -> SandboxProcess implementations
│   │   │   ├── env_policy.py           # Strict worker env allowlist & secret-strip policy
│   │   │   ├── oci.py                  # Production hardened OCI (--internal / --network=none)
│   │   │   ├── host_os.py              # Non-prod macOS sandbox-exec / Linux bwrap (fail-closed)
│   │   │   └── in_container.py         # Non-prod parallel unprivileged --worker-user adapter
│   │   ├── harnesses/                  # Open HarnessRegistry + thin HarnessDriver adapters
│   │   │   ├── registry.py             # Dynamic driver registration & harness_options validation
│   │   │   ├── runner.py               # HarnessWorker (WorkerPort) orchestrating SandboxProcess
│   │   │   ├── usage.py                # Lossless raw token tracker & OTel gen_ai.* span attributes
│   │   │   ├── acp.py                  # Universal Agent Client Protocol driver (agent-client-protocol)
│   │   │   ├── codex.py                # Thin Codex CLI driver (codex exec --json)
│   │   │   ├── claude.py               # Thin Claude CLI driver (claude -p stream-json)
│   │   │   ├── gemini.py               # Thin Gemini CLI driver (headless stream-json)
│   │   │   └── scripted.py             # $0 deterministic CI / contract test driver
│   │   └── egress/                     # Outbound HTTP, MCP & LLM Proxy containment
│   │       ├── ssrf.py                 # Shared DNS-pinned httpx.AsyncBaseTransport (no redirects)
│   │       ├── http_client.py          # Connector HTTP dispatch + secret injection + response caps
│   │       ├── mcp_client.py           # Official mcp streamable_http_client + pinned_tools_sha256 guard
│   │       ├── llm_proxy.py            # LlmBudgetProxy (/llm-proxy/*, 0ms stream sever, token metering)
│   │       └── pricing.py              # genai-prices adapter (Decimal -> int micros + unpriced_tokens)
│   ├── company/                        # L2: Unique 0->1 Agent-Native Company OS
│   │   ├── company.py                  # Sovereign Node bootstrap, start == recover, 0ms Company Pause
│   │   ├── workspaces.py               # Dual-Plane Workspace registry (company + attached_git)
│   │   ├── triggers.py                 # Cron/Timer/Signal triggers, $0 air-gapped precheck, circuit breaker
│   │   ├── signals.py                  # Inbound HMAC verification, dedup, 4-step Signal-Before-Wait router
│   │   ├── work.py                     # Unified Work board (open/claim, updates_json, dependencies, cancel)
│   │   ├── scheduler.py                # Partitioned priority dispatch, P1 reserve, aging, lease recovery
│   │   ├── verification_gate.py        # 3-Tier Verification Gate, Changesets, clean-room audit, [Undo]
│   │   ├── memory.py                   # 3-Plane Memory, <=2KiB index, Taste Anchor mirror, Sleep-Time GC
│   │   ├── outbound.py                 # OutboundGateway orchestration, commons quota, Query-First probe
│   │   ├── proposals.py                # 4 Human Stops ledger, payload_sha256 CAS, fulfillment engine
│   │   ├── briefing.py                 # Time-compressed founder Briefing & spend/quota telemetry
│   │   ├── mcp_tools.py                # Worker-plane 8-tool /mcp dispatcher & mode visibility guard
│   │   └── events.py                   # In-process SSE event broadcaster with Last-Event-ID replay buffer
│   ├── api/                            # L3: Split HTTP listeners & Pydantic v2 schemas
│   │   ├── auth.py                     # Constant-time host.token, loopback Host guard, ephemeral run tokens
│   │   ├── schemas.py                  # Strict Pydantic v2 request/response DTOs (OpenAPI source)
│   │   ├── control_app.py              # 127.0.0.1 Control Plane FastAPI app (/api/v1, /healthz)
│   │   ├── worker_app.py               # Isolated Worker Plane FastAPI app (/mcp, /llm-proxy/* ONLY)
│   │   └── routes_ops.py               # Modular Control Plane operational routes under /api/v1
│   ├── server.py                       # Process lifecycle wiring dual listeners + node.lock + recovery
│   └── cli.py                          # Thin headless CLI client over 127.0.0.1 /api/v1
├── tests/                              # Layer B: $0 offline, zero-skip deterministic test suite
│   ├── architecture/                   # AST DAG, sqlite3/subprocess confinement, purity, schema/doc parity
│   ├── domain/                         # Pure unit tests + Hypothesis property & RuleBasedStateMachine fuzzing
│   ├── platform/                       # Real SQLite WAL, git CLI, O_NOFOLLOW, AES-GCM, SSRF, MCP pin, sandboxes
│   ├── company/                        # Service invariants, recovery, pauses, quotas, 3-Plane memory, verification
│   ├── formal_mbt/                     # 6 live ephemeral ITF Model-Based Conformance suites (pytest -m formal_mbt)
│   ├── api/                            # Split listener isolation, host.token, HMAC webhooks, SSE Last-Event-ID
│   └── e2e/                            # Full-stack live HTTP + /mcp + /llm-proxy deterministic flows
├── evals/                              # Layer C (local): strictly black-box harness workbench (0 src/ imports)
└── docs/                               # Evergreen canonical specifications checked by check_docs.py
```

---

## 3. Five Cross-Protocol Seam Invariants

Each Quint model verifies one core state machine independently; the deterministic integration and E2E suites lock the five boundary seams connecting them:

1. **Seam 1 (`WorkQueue` ↔ `ExternalGateway` — Symmetric External World):** An inbound webhook carrying an invalid HMAC signature or expired timestamp fails closed at `POST /api/v1/signals` without touching `external_signals` or `work`. Valid duplicate deliveries drop at `$0` via `UNIQUE(connector_id, external_event_id)`. Outbound `read` timeouts fail retryably without creating `unknown` deadlocks; outbound write/financial timeouts trigger Query-First reconciliation and wake `waiting` `Work` atomically without lost wakeups.
2. **Seam 2 (`WorkQueue` ↔ `VerificationGate` — Decoupled Execution vs. Publication):** `work` owns scheduling (`partition_key`, `priority`, `lease_until`), `owned_paths`, and `latest_update_seq`, while `changesets` owns `0..N` Git landings per `Work`. Authenticated Worker Plane `git push` validates and lands `Changesets` independently of turn exit, clean `exit 0` settles `Work` naturally to `done`, server-snapshotted `submitted_update_seq` prevents landing stale audited/proposed commits after founder steering, and every `Changeset` supports independent 1-click `[Undo]` without corrupting `Work` history.
3. **Seam 3 (`VerificationGate` ↔ `MemoryLifecycle` — Controlled Compounding Memory):** Every workspace submission enforces exclusive `company:memory/agents/<slug>/**` ownership, blocks writes to retired agent archives, enforces `max_company_memory_bytes`, protects Founder `resolution_note` Taste Anchors from silent GC deletion, and aborts Sleep-Time GC via CAS if a concurrent promotion advances `main`.
4. **Seam 4 (`ExternalGateway` ↔ `CommonsQuota` ↔ `RuntimeContainment` — Hard Custody & Fairness):** `connector` secrets never reach `LlmBudgetProxy` and `llm_provider` secrets never reach `OutboundGateway`. Unpinned MCP tool-definition drift fails closed with a `critical` `Finding` before execution. Shared connector quotas reserve `p1_reserved_calls`, never refund on failure/crash, and isolate `audit_daily` caps so audit exhaustion never stalls `execute` work.
5. **Seam 5 (`RuntimeContainment` ↔ All Protocols — `0ms` Pause & `start == recover`):** `Company Pause` serializes on `workspace_git_lock`, commits `paused`, revokes every `mcp_token` and `llm_proxy_token` in `0ms`, kills active `SandboxProcess` and check processes, marks killed runs `unknown_killed` (`cost_micros = NULL`), marks interrupted writes `unknown`, and requeues active `Work`. Restarting after any crash converges every in-flight state idempotently through the exact same `start == recover` routine.

---

## 4. Three-Layer Verification Architecture

Sourdough keeps deterministic engineering verification cleanly separated from non-deterministic frontier-agent evaluation:

- **Layer A — Formal Protocol Truth (`specs/formal/`):** Single-source Quint models prove concurrency, crash convergence, budget conservation, memory safety, and security invariants *before* production code changes.
- **Layer B — Deterministic Runtime Truth (`tests/` + `evals --suite dev`):** `$0`, offline, zero-skip execution of AST architecture guards, pure domain + `Hypothesis` property/stateful fuzzing, real substrate and 3-Port contract tests, all 6 live ephemeral ITF MBT suites (`tests/formal_mbt/`), and full-stack deterministic E2E flows.
- **Layer C — Non-Deterministic Capability Evaluation (`evals --suite live` & External Suites):** Run only after Layers A and B are 100% green, ensuring capability measurements reflect real architectural and agent behavior rather than deterministic runtime defects.
