# Code Quality, Dual-Discipline Engineering & Agentic SDLC Standards

Document Class: **Normative Engineering Standard** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [AI-Native SDLC & Evals](eval-design.md) · [Implementation Architecture](implementation-architecture.md) · [Delivery Lifecycle](lifecycle.md) · [Design Conventions](../conventions.md)

This document defines Sourdough's code-level architecture patterns, mechanical CI quality gates, dual engineering discipline across deterministic and non-deterministic subsystems, and the agent-assisted development loop used to build and maintain the repository without structural decay.

---

## 1. Golden Engineering Principles

Every module in `src/sourdough/` MUST uphold six practical design principles. Prose guidelines alone do not prevent architectural drift; every structural rule below is paired with a mechanical gate in §2.

1. **Strict 3-Tier Acyclic Package Dependency Graph:** Imports MUST strictly follow [implementation-architecture.md §2](implementation-architecture.md#2-package-dependency--boundary-enforcement):
   - **Tier 0 (`foundation/`):** Stdlib, `pydantic`, `structlog`, `opentelemetry-api` (`sqlalchemy`/`alembic` ONLY inside `foundation/storage/`; lazy `opentelemetry-sdk`/OTLP exporters ONLY inside `foundation/telemetry.py`). Separate `sdk/` (`sd` CLI & `sourdough_client`) MUST stay stdlib-only with zero Plane 1 imports.
   - **Tier 1 (`runtime/`, `agent/`, `company/`, `external/` — 100% mutually disjoint):** Each Tier 1 package imports ONLY from `foundation/` (plus its permitted third-party packages: `croniter` for `company/`; `pydantic` and lazy optional protocol SDKs such as `mcp` for `external/`, NEVER raw unguarded `httpx` sockets or `SecretStore`). Zero imports are permitted between any two Tier 1 packages.
   - **Tier 2 (`server.py` / `server_wiring.py` / `cli.py`):** Single Composition Root (`server.py` + acyclic helper `server_wiring.py`) wiring all Tier 1 packages and `importlib.metadata.entry_points("sourdough.connectors")`; thin operator CLI (`cli.py`) talking strictly to `:8080` / `control.sock` (never importing `server.py`, `server_wiring.py`, or raw DB drivers).
2. **Functional Core, Imperative Shell:** Business decisions (5-step dynamic policy & `Permissions Boundary` evaluation, `Operational Pause (Kill Switch)` checks, double-entry conservation arithmetic, monotonic `fencing_token` checks, `EventRouter` topic matching, Git `pre-receive` path/size policy evaluation) MUST live in pure, side-effect-free functions with zero I/O, invoked by thin imperative service/adapter shells.
3. **Repository + Bounded-Context `UnitOfWork` (`with uow:`):** All authoritative persistence and transaction boundaries (`BEGIN IMMEDIATE` writes, `BEGIN DEFERRED` SQLite reads / `READ ONLY` PostgreSQL reads, `commit`, `rollback`) MUST reside behind bounded-context Store Protocols composed on `UnitOfWork` in `foundation/contracts/state.py` (implemented in `foundation/storage/`). External network, sandbox, Git, connector, or model I/O (`Dispatch`) MUST execute strictly outside `with uow:`.
4. **Thin Handlers & Thin Adapters (No God Files):** `ActionGateway` (`company/gateway.py`) owns only the admission pipeline; individual action handlers MUST live in focused modules (`company/handlers/`) and external calls MUST delegate to `ConnectorService` (`company/connectors/`). Every infrastructure port driver or external connector adapter (`runtime/sandbox/*`, `runtime/repos/*`, `runtime/secrets/*`, `runtime/events/*`, `runtime/proxy/*`, `external/*`, `agent/adapters/*`) MUST stay a thin stateless protocol translator with zero embedded business policy.
5. **Parse at the Boundary, Type Strictly Inside:** Parse untrusted inputs (`config.json`, HTTP/MCP payloads, webhook payloads, CLI output, external connector responses) once at the edge using `Pydantic v2`. Pass immutable domain objects (`@dataclass(frozen=True, slots=True)`), typed identifiers (`agent_id`, `subject_id`, `shift_id`, `outbox_id`, `fencing_token`, `commit_sha`), and integer minor units (64-bit `int`) internally—NEVER `float` for money and NEVER untyped `dict[str, Any]` across internal module boundaries. Use `Discriminated Union` + `match/case` + `typing.assert_never` for finite state machines and admission/reconciliation dispositions; use a clean domain exception hierarchy (`SourdoughError`) for unexpected operational errors rather than forcing boilerplate monadic wrappers on every function.
6. **Explicit Dependency Injection & Bounded Everything:** Wire all dependencies once in the single Composition Root (`server.py` / `server_wiring.py` / `cli.py`) via constructor injection—ZERO module-level mutable singletons or service locators. Inject `Clock` and `IdGenerator` protocols (never call `time.time()`, `datetime.now()`, or `uuid.uuid4()` directly in pure decision logic). Bound every loop, queue, batch size, retry count, timeout, HTTP body, and captured output buffer with an explicit named upper-bound constant.

---

## 2. Mechanical CI Enforcement (Four Practical Gates)

Quality and architectural boundaries MUST be enforced mechanically on every PR on `ubuntu-24.04` using a compact, fast four-tool Python 3.14 stack configured in `pyproject.toml`:

| Gate | Tool | Mandatory Checks |
|---|---|---|
| **1. Format, Lint & Complexity** | `ruff` | `ruff format --check src tests` and `ruff check src tests` covering `E`, `F`, `I`, `UP`, `B`, `SIM`, `TRY`, `RUF`, `T20` (no `print()`), plus complexity ceilings (`C901` max complexity `<= 10`, `PLR0912` max branches `<= 10`, `PLR0913` max args `<= 6`, `PLR0915` max statements `<= 40`). |
| **2. Strict Static Typing** | `mypy --strict src tests` + `src/sourdough/py.typed` | Zero implicit `Any` on public boundaries, strict Protocol/dataclass checking, unused code detection, and static exhaustiveness checking (`assert_never`) on all state-machine and disposition unions. |
| **3. Actionable AST Architecture Guard** | `tests/unit/test_architecture.py` *(stdlib `ast`, zero extra deps)* | (a) Strict 3-tier layer import rules (zero cross-imports among `runtime/`, `agent/`, `company/`, `external/`; zero `sqlite3`/`sqlalchemy` outside `foundation/storage/`; zero raw `httpx`/`SecretStore` in `external/`; strict acyclic `server_wiring.py` Tier 2 boundary; zero `tests/fakes/` or `evals/` in `src/`; zero `src/sourdough/` imports in `evals/`); (b) Module size guard (**soft target `<= 350` LOC**, **hard cap `<= 500` LOC** for standard modules and **`<= 300` LOC** for thin adapters, governed by the cohesion guardrail and `ScopedLocException` protocol in §6); (c) Zero direct `time.time()`/`datetime.now()`/`print()` inside pure decision modules under `company/access/`, `company/pause.py`, `company/events/`, `company/ledger/`; (d) Operational resilience fitness gates: zero broad `contextlib.suppress(Exception)` / `contextlib.suppress(BaseException)` in `src/sourdough/`, mandatory explicit `timeout=` on every `subprocess.{run,check_output,check_call}`, and mandatory `.limit(...)` on every executed multi-row `sa.select(...)` in `foundation/storage/stores_*.py`. Every failure MUST emit an **actionable remediation message** stating *why* the rule exists and *which pattern/module* to refactor into. |
| **4. Contract-, Boundary- & Invariant-First Tests (`< 60s`, `$0`)** | `pytest` + `pytest-asyncio` *(+ targeted `hypothesis`)* | Implementation-decoupled verification (avoiding brittle mocks of private helpers, `ADR-29`): (a) Offline `$0` unit & public-boundary flow suites (`tests/unit/`, `tests/flows/`); (b) Backend-agnostic **Contract Test Suites** (`tests/contracts/` for all 5 Pluggable Ports — `SandboxRuntime`, `RepoStore`, `StateStore`, `SecretStore`, `EventTransport` — plus `ConnectorAdapter`) that every implementation MUST pass identically; (c) Stateful property-based tests (`Hypothesis` `RuleBasedStateMachine`) on the three highest-risk core invariants: **double-entry `Ledger` conservation & immutability**, **dynamic `Policy` + `Permissions Boundary` evaluation & non-escalating delegation**, and **`Inbox` Work Lease / `fencing_token` concurrency**. |

### Baseline `pyproject.toml` Tooling Shape
- Package layout MUST use `src/sourdough/` with a PEP 561 `py.typed` marker and hash-pinned `requirements-dev.lock`.
- Optional SDK extras (`openshell`, `docker`, `github`, `mcp`, `postgres`, `nats`, `otel`) MUST be imported lazily so unit CI and single-backend installations remain isolated and fast.

---

## 3. Dual Engineering Discipline: Deterministic Core vs. Non-Deterministic Frontier

Sourdough combines a **deterministic institutional kernel** with **non-deterministic AI agents and live external services**. Mixing their engineering assumptions or test strategies produces either brittle tests or unverified safety holes. Every subsystem belongs strictly to one zone:

| Dimension | Zone A · Deterministic Core | Zone B · Non-Deterministic Frontier |
|---|---|---|
| **Subsystems** | Core Company OS (`Policy Engine`, `Operational Pause`, `Inbox` Lease/Fencing, `TimerScheduler`, `EventRouter`, `Ledger`, `ActionGateway`, `ConnectorService` `Prepare -> Dispatch -> Finalize / Reconcile`), `StateStore`, `RuntimeConfig`, `SecretStore`, `ShiftTokenRegistry`, `Git Proxy` `pre-receive` path gate, `SandboxPolicy` | Unified ACP coding harnesses (`acpx --ttl 2` driving `codex`, `claude`, `gemini`), extensible `AgentAdapter` plugins, employee-owned `/repo/agents/<id>/` (`AGENTS.md`, `.agents/skills/`, `MEMORY.md`), research & operational judgment, memory consolidation shifts, live external service responses |
| **Correctness Model** | Identical inputs MUST produce identical outputs. Any deviation is a **defect**. | Identical inputs MAY legitimately take different reasoning paths, tool sequences, or phrasings. Correctness is defined by **authoritative post-conditions and invariants**. |
| **Code & Boundary Rules** | Pure domain decision functions (`Policy Engine`, `Operational Pause`, double-entry ledger math, `fencing_token`, event topic routing, `pre-receive` path policy) MUST make zero LLM, filesystem, or network calls and accept injected `Clock`/`IdGenerator`. Imperative shells and port adapters (`StateStore`, `SecretStore`, `ConnectorService` `Dispatch`) perform their specified storage/secret/connector I/O strictly outside write transactions behind swappable Protocols, keeping unit suites `$0` and network-free. Bounded collections/retries and fail-closed invariants apply throughout. | NEVER build duplicate tool loops or custom context compaction when a first-class ACP harness exists; lock the **seam** deterministically (`Pydantic` action schemas, `ShiftToken`, `connector_outbox` receipts, Layer 1 global/system staging outside `/repo`, and `pre-receive` `AGENTS.md`/`MEMORY.md` sanity gates); NEVER trust agent prose as proof of state change (only DB commits, Git `commit_sha`, and external receipts are authoritative); record full shift traces (`AgentStateDir` JSONL). |
| **Verification Strategy** | **PR-blocking on every PR (`$0`, `0%` flake tolerance, `ADR-29`):** contract- and boundary-first tests (AST guard, `tests/contracts/`, stateful `Hypothesis` invariants, public-API `tests/flows/`), Board Client checks (`apps/client/`), and deterministic simulator-backed black-box `evals/` (`evals-offline` via loopback `DockerSandboxTwin`, `0` imports from `src/sourdough/`). | **Two-loop separation ([`eval-design.md`](eval-design.md), `ADR-29`..`ADR-30`):**<br>1. **Loop 1 — PR-Blocking Deterministic Verification (`tests/`, `apps/client/`, & offline `evals/`, `$0`):** Scripted/fake agent adapters and loopback `DockerSandboxTwin` + domain twins verifying malformed tool arguments, timeouts, mid-shift `Operational Pause`, non-fast-forward Git conflicts, crash recovery, and multi-domain cold-start contracts.<br>2. **Loop 2 — Non-Blocking Async Live-Model `evals/` (`.github/workflows/evals-live.yml`, `0` imports from `src/sourdough/`, never blocks PRs):** Live lightweight-tier (`gpt-6-luna`) Docker rehearsals graded on authoritative DB/Git/`company.scorecard` outcomes under explicit cost/turn/timeout caps for trace-driven hill-climbing. |

---

## 4. Agentic SDLC Loop (Building & Evolving Sourdough With Coding Agents)

When engineers and coding agents build Sourdough together, every change MUST follow a six-step closed verification loop designed to prevent context decay and silent structural drift:

```mermaid
flowchart LR
  Map["1. Navigate via AGENTS.md Map\n& Canonical SPEC.md"] --> Spec["2. Plan & Spec First\n(REQ-* + Acceptance Oracles)"]
  Spec --> Slice["3. Single-Slice Implementation\nin Isolated Worktree"]
  Slice --> Gates["4. Four Mechanical CI Gates\n(ruff · strict types · AST guard · pytest)"]
  Gates -->|Actionable lint/test failure| Slice
  Gates -->|All green| Eval["5. Independent Fresh-Context Review\n& End-to-End Trace Verification"]
  Eval -->|Gaps found| Slice
  Eval -->|Verified| Merge["6. Merge, Update JSON Progress\n& Periodic Anti-Entropy Cleanup"]
```

1. **Map, Not Manual (`AGENTS.md`):** Root `AGENTS.md` MUST stay concise (`<= 100` lines), acting strictly as a navigation map to [SPEC.md](../SPEC.md), [core-os-design.md](core-os-design.md), [code-standards.md](code-standards.md), [implementation-architecture.md](implementation-architecture.md), and [lifecycle.md](lifecycle.md).
2. **Full-Hierarchy Spec First & Structural Root-Cause Fixes:** Before editing `src/`, inspect the full owning specification hierarchy (`intent.md`, `SPEC.md`, domain specs) and align the scoped `spec.md`, requirement IDs (`REQ-*`), layer boundaries, and boundary-first acceptance oracles. Fix systemic failure classes structurally at their architectural boundary rather than layering edge-case workarounds, magic constants, or prompt band-aids.
3. **Structured Machine-Readable Progress & Default-FAIL Criteria:** Multi-session milestones MUST track feature/requirement checklists in structured JSON where every criterion starts as `passes: false` and flips to `true` ONLY when linked to objective command/trace verification evidence.
4. **Incremental Single-Slice Commits & 1:1 Doc–Code–Test Parity:** Deliver one narrow, reviewable vertical slice per PR (e.g., one architectural boundary + Port/flow tests), synchronizing the change spec, all affected canonical master docs, implementation code, and boundary/contract/flow tests together in the same PR so `main` documentation and runtime code never diverge.
5. **Generator vs. Fresh-Context Evaluator Separation:** For consequential changes (authority, secrets, sandbox isolation, proxy policies, storage transactions, financial accounting), an independent fresh-context review MUST inspect the diff, boundary compliance, negative-space/failure paths, and real execution traces.
6. **Periodic Anti-Entropy & Doc-Gardening:** At the close of each delivery milestone, run a dedicated cleanup pass to remove dead code, review modules approaching the `350`-LOC soft target for genuine domain or pure-vs.-effectful splits (§6), and verify zero broken doc links or stale specification references.

---

## 5. Day-1 Observability, Security Audit & Secret Hygiene (`ADR-14`)

- Operational telemetry MUST instrument traces and metrics directly via standard OpenTelemetry API/SDK (`foundation/telemetry.py`, following `gen_ai.*` Semantic Conventions and propagating W3C `traceparent` headers) alongside structured JSON logging (`structlog` + `contextvars`) binding `(instance_id, agent_id, shift_id, outbox_id, trace_id, span_id)` automatically across async boundaries—with zero custom observability port wrapper and zero telemetry writes into Core `StateStore` SQL tables.
- Prompt and raw tool-argument content capture (`gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.system_instructions`) MUST default to `OFF` (explicit opt-in only).
- A mandatory `foundation/scrubbing.py` processor MUST run at the front of every telemetry, logging, JSONL, and `audit_log` serialization path so credentials, `ShiftToken`s, and authorization headers can NEVER leak to stdout, stderr, OTLP exports, or database rows.
- Security and governance mutations MUST append to `audit_log` inside the same `UnitOfWork` transaction as the state change (and boundary denials synchronously before returning), carrying the active W3C `trace_id`; `AuditStore` MUST NEVER expose `UPDATE` or `DELETE` methods on `audit_log`.
- `print()` in `src/sourdough/` (excluding stdout JSON emission inside Plane 2 `sdk/cli.py` and operator `cli.py`) is prohibited (enforced by `ruff` `T20`).

---

## 6. Proportionality, Cohesion Guardrails & Scoped Exceptions

Concrete repository standards MUST strengthen architectural safety without forcing artificial ceremony or fracturing cohesive modules.

### 6.1 Cohesion Over Arbitrary Line Counters
- The `<= 500` LOC standard cap (`<= 300` LOC thin-adapter cap) and `350`-LOC soft target in `tests/unit/test_architecture.py` guard against incohesive monoliths—they MUST NEVER be satisfied by splitting one cohesive state machine or protocol owner into thin pass-through wrappers.
- When a module approaches its ceiling, split strictly along a genuine hidden design decision, a distinct domain authority, or a pure-decision vs. imperative-shell seam.
- Centralize every safety, authorization, conservation, and lifecycle-transition invariant in its single authoritative owner (`foundation/` or owning `company/` domain core); keep volatile feature orchestration and presentation surfaces local, concrete, and easy to delete or replace.

### 6.2 Deliberately Omitted Ceremony (Domain Proportionality)
| Omitted Mechanism | Why It Is Disproportionate in Sourdough | Condition That Would Reintroduce It |
|---|---|---|
| **Static-memory / zero-dynamic-allocation rules** | Plane 1 is a Python control plane operating over bounded SQLite transactions, bounded queues, and external LLM/sandbox I/O rather than a hard real-time kernel. | Introducing a sub-millisecond embedded execution kernel inside Sourdough itself. |
| **Multi-region distributed consensus across Plane 1 stores** | `1 Instance = 1 Company` (`ADR-08`) uses a single authoritative transactional `StateStore` (`SQLite` default / swappable `Postgres`) with monotonic fencing tokens on worker leases. | Multi-active geo-replicated Plane 1 control planes serving one company simultaneously. |
| **Heavyweight DI containers or dynamic plugin registries** | Explicit constructor wiring in `server.py` plus stdlib `importlib.metadata.entry_points` satisfies all 5 pluggable ports and `external/` connectors without hidden resolution magic. | Proven runtime requirement for hot-reloading arbitrary untrusted in-process code. |

### 6.3 Scoped Exception Protocol (`SCOPED_LOC_EXCEPTIONS`)
- Any temporary deviation from a module size cap MUST be declared explicitly in `SCOPED_LOC_EXCEPTIONS` inside `tests/unit/test_architecture.py`—never via undocumented check disabling or silent threshold inflation.
- Every entry MUST carry four non-empty fields enforced fail-closed by `test_architecture.py`:
  1. **Bounded cap (`max_loc`)**: A concrete ceiling above the default cap (never unbounded).
  2. **Technical rationale**: Why splitting immediately would harm module cohesion or interface depth.
  3. **Compensating safety control**: Existing boundary, contract, or property tests preserving behavioral invariants.
  4. **Expiry / burn-down trigger**: Concrete milestone or structural condition under which the exception will be reduced or removed.

| Exception ID & Scope | Technical Rationale | Compensating Control | Expiry / Burn-Down Trigger |
|---|---|---|---|
| *(None active — `SCOPED_LOC_EXCEPTIONS = {}`)* | — | — | — |
