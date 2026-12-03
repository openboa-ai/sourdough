# Code Quality, Dual-Discipline Engineering & Agentic SDLC Standards

Document Class: **Normative Engineering Standard** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Implementation Architecture](implementation-architecture.md) · [Development Lifecycle](lifecycle.md) · [Design Conventions](../conventions.md)

This document defines Sourdough's code-level architecture patterns, mechanical CI quality gates, dual engineering discipline across deterministic and non-deterministic subsystems, and the agent-assisted development loop used to build and maintain the repository without structural decay.

---

## 1. Golden Engineering Principles

Every module in `src/sourdough/` MUST uphold six practical design principles. Prose guidelines alone do not prevent architectural drift; every structural rule below is paired with a mechanical gate in §2.

1. **Acyclic Package Dependency Graph:** Imports MUST strictly follow the canonical dependency table in [implementation-architecture.md](implementation-architecture.md#2-package-dependency--boundary-enforcement): `foundation/` (stdlib, `structlog`, `opentelemetry-api`, `pydantic`; `foundation/contracts/` pure interfaces; `sqlalchemy`/`alembic` ONLY inside `foundation/storage/`; lazy `opentelemetry-sdk`/OTLP exporters ONLY inside `foundation/telemetry.py`) -> `runtime/` (`foundation/` only) and `external/` (`foundation/contracts/connector` only — NEVER `company/`, `runtime/`, `agent/`, `SecretStore`, or DB drivers) -> `agent/` (`foundation/`, `runtime/`) and `company/` (`foundation/contracts/` Protocols & DTOs and `runtime/` protocols/config/proxy/events ONLY — NEVER `external/`, `agent/`, database drivers, or sandbox/Git/external-service SDKs) -> `resident.py` / `cli.py` (Composition Root wiring all tiers + `entry_points("sourdough.connectors")`). Reverse or cross-tier imports MUST fail CI.
2. **Functional Core, Imperative Shell:** Business decisions (5-step dynamic policy & `Permissions Boundary` evaluation, `Operational Pause (Kill Switch)` checks, double-entry conservation arithmetic, monotonic `fencing_token` checks, `EventRouter` topic matching, Git pkt-line ref policy parsing) MUST live in pure, side-effect-free functions with zero I/O, invoked by thin imperative service/adapter shells.
3. **Repository + Unit of Work (`with uow:`):** All authoritative persistence and transaction boundaries (`BEGIN IMMEDIATE` / `commit` / `rollback`) MUST reside behind `StateStore` / `UnitOfWork` in `foundation/storage/`. External network, sandbox, Git, connector, or model I/O (`Dispatch`) MUST execute strictly outside `with uow:`.
4. **Thin Handlers & Thin Adapters (No God Files):** `ActionGateway` (`company/gateway.py`) owns only the admission pipeline; individual action handlers MUST live in focused modules (`company/handlers/`) and external calls MUST delegate to `ConnectorService` (`company/connectors/`). Every infrastructure port or connector adapter (`runtime/sandbox/*`, `runtime/repos/*`, `runtime/proxy/*`, `runtime/secrets/*`, `runtime/events/*`, `external/*`, CLI adapters) MUST stay a thin stateless protocol translator with zero embedded business policy.
5. **Parse at the Boundary, Type Strictly Inside:** Parse untrusted inputs (`config.json`, HTTP/MCP payloads, webhook payloads, CLI output, external connector responses) once at the edge using `Pydantic v2`. Pass immutable domain objects (`@dataclass(frozen=True, slots=True)`), zero-overhead branded `NewType` identifiers (`AgentId`, `SubjectId`, `ShiftId`, `OutboxId`, `FencingToken`, `MinorAmount`, `CommitSha`), and integer minor units (`MinorAmount`) internally—NEVER `float` for money and NEVER untyped `dict[str, Any]` across internal module boundaries. Use `Discriminated Union` + `match/case` + `typing.assert_never` for finite state machines and admission/reconciliation dispositions; use a clean domain exception hierarchy (`SourdoughError`) for unexpected operational errors rather than forcing boilerplate monadic wrappers on every function.
6. **Explicit Dependency Injection & Bounded Everything:** Wire all dependencies once in the single Composition Root (`resident.py` / `cli.py`) via constructor injection—ZERO module-level mutable singletons or service locators. Inject `Clock` and `IdGenerator` protocols (never call `time.time()`, `datetime.now()`, or `uuid.uuid4()` directly in domain logic). Bound every loop, queue, batch size, retry count, timeout, HTTP body, and captured output buffer with an explicit named upper-bound constant.

---

## 2. Mechanical CI Enforcement (Four Practical Gates)

Quality and architectural boundaries MUST be enforced mechanically on every PR using a compact, fast four-tool Python 3.14 stack configured in `pyproject.toml`:

| Gate | Tool | Mandatory Checks |
|---|---|---|
| **1. Format, Lint & Complexity** | `ruff` | `ruff format --check src tests` and `ruff check src tests` covering `E`, `F`, `I`, `UP`, `B`, `SIM`, `TRY`, `RUF`, `T20` (no `print()`), plus complexity ceilings (`C901` max complexity `<= 10`, `PLR0912` max branches `<= 10`, `PLR0913` max args `<= 6`, `PLR0915` max statements `<= 40`). |
| **2. Strict Static Typing** | `ty` or `basedpyright` (`strict`) + `src/sourdough/py.typed` | Zero implicit `Any` on public boundaries, strict `NewType` checking, unused code detection, and static exhaustiveness checking (`assert_never`) on all state-machine and disposition unions. |
| **3. Actionable AST Architecture Guard** | `tests/unit/test_architecture.py` *(stdlib `ast`, zero extra deps)* | (a) Layer import rules (`company/`, `runtime/`, `agent/`, `external/` MUST NOT import `sqlite3` or `sqlalchemy`; `company/` MUST NOT import `external/`, `openshell`, `docker`, or `githubkit`; `external/` MUST NOT import `company/`, `runtime/`, `agent/`, `StateStore`, or `SecretStore`; `agent/` MUST NOT import `StateStore` or `SecretStore`; `src/` MUST NOT import `tests/fakes/`); (b) Module size guard (**soft target `<= 350` LOC**, **hard cap `<= 500` LOC** for standard modules and **`<= 300` LOC** for thin adapters); (c) Zero direct `time.time()`/`datetime.now()`/`print()` inside `company/domain/`. Every failure MUST emit an **actionable remediation message** stating *why* the rule exists and *which pattern/module* to refactor into. |
| **4. Unit, Contract & Stateful Invariant Tests** | `pytest` + `pytest-asyncio` *(+ targeted `hypothesis`)* | (a) Offline `$0` unit suites; (b) Backend-agnostic **Port & Adapter Contract Test Suites** (`tests/contracts/` for `StateStore`, `SecretStore`, `SandboxRuntime`, `RepoStore`, `EventTransport`, `ConnectorAdapter`) that every adapter implementation MUST pass identically; (c) Stateful property-based tests (`Hypothesis` `RuleBasedStateMachine`) on the three highest-risk core invariants: **double-entry `Ledger` conservation & immutability**, **dynamic `Policy` + `Permissions Boundary` evaluation & non-escalating delegation**, and **`Inbox` Work Lease / `fencing_token` concurrency**. |

### Baseline `pyproject.toml` Tooling Shape
- Package layout MUST use `src/sourdough/` with a PEP 561 `py.typed` marker and hash-pinned `requirements-dev.lock`.
- Optional SDK extras (`openshell`, `docker`, `github`, `postgres`) MUST be imported lazily so unit CI and single-backend installations remain isolated and fast.

---

## 3. Dual Engineering Discipline: Deterministic Core vs. Non-Deterministic Frontier

Sourdough combines a **deterministic institutional kernel** with **non-deterministic AI agents and live external markets**. Mixing their engineering assumptions or test strategies produces either brittle tests or unverified safety holes. Every subsystem belongs strictly to one zone:

| Dimension | Zone A · Deterministic Core | Zone B · Non-Deterministic Frontier |
|---|---|---|
| **Subsystems** | Core Company OS (`Policy Engine`, `Operational Pause`, `Inbox` Lease/Fencing, `TimerScheduler`, `EventRouter`, `Ledger`, `ActionGateway`, `ConnectorService` `Prepare -> Dispatch -> Finalize / Reconcile`), `StateStore`, `RuntimeConfig`, `SecretStore`, `ShiftTokenRegistry`, `Git Proxy` pkt-line policy, `SandboxPolicy` | Frontier coding agent CLIs (`codex_cli`, `claude_cli`, `gemini_cli`), prompts/`AGENTS.md`/`skills/`, research & strategy judgment, memory consolidation shifts, live external service responses |
| **Correctness Model** | Identical inputs MUST produce identical outputs. Any deviation is a **defect**. | Identical inputs MAY legitimately take different reasoning paths, tool sequences, or phrasings. Correctness is defined by **authoritative post-conditions and invariants**. |
| **Code & Boundary Rules** | Pure domain decision functions (`Policy Engine`, `Operational Pause`, double-entry ledger math, `fencing_token`, event topic routing, pkt-line policy) MUST make zero LLM, filesystem, or network calls and accept injected `Clock`/`IdGenerator`. Imperative shells and port adapters (`StateStore`, `SecretStore`, `ConnectorService` `Dispatch`) perform their specified storage/secret/connector I/O strictly outside write transactions behind swappable Protocols, keeping unit suites `$0` and network-free. Bounded collections/retries and fail-closed invariants apply throughout. | NEVER build custom tool loops or custom context compaction when a first-class CLI exists; lock the **seam** deterministically (`Pydantic` tool schemas, `ShiftToken`, `connector_outbox` receipts, projected `AGENTS.md`/`skills/`); NEVER trust agent prose as proof of state change (only DB commits, Git `commit_sha`, and external receipts are authoritative); record full shift traces (`AgentStateDir` JSONL). |
| **Verification Strategy** | **Mandatory on every PR (`$0` CI, `0%` flake tolerance):** fast unit tests, shared Port Contract suites (`tests/contracts/`), and stateful `Hypothesis` invariant suites. | **Three strictly separated tiers (never mixed into unit CI):**<br>1. **Tier 1 — Plumbing & Fault-Injection (`$0`, every PR):** Scripted/fake agent adapters verifying malformed tool arguments, timeouts, mid-shift `Pause`, non-fast-forward Git conflicts, and crash recovery.<br>2. **Tier 2 — Live Lightweight Smoke (milestone/release):** Real CLI + proxy + isolated sandbox + remote Git single-shift canary under tight token/cost ceilings.<br>3. **Tier 3 — Behavioral Evals (`evals/`, isolated suite):** Code-based graders checking authoritative DB/Git/ledger state, supplemented by rubric-based graders where semantic quality matters, measured over multiple trials with **`pass@k`** (capability ceiling) and **`pass^k`** (operational reliability floor, e.g., `pass^3`), plus mandatory transcript review. |

---

## 4. Agentic SDLC Loop (Building & Evolving Sourdough With Coding Agents)

When engineers and coding agents build Sourdough together, every change MUST follow a six-step closed verification loop designed to prevent context decay, "vibe coding," and silent structural drift:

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

1. **Map, Not Manual (`AGENTS.md`):** Root `AGENTS.md` MUST stay concise (`<= 100` lines), acting strictly as a navigation map to [SPEC.md](../SPEC.md), [code-standards.md](code-standards.md), [implementation-architecture.md](implementation-architecture.md), and [lifecycle.md](lifecycle.md) so repository truth never forks into stale prose.
2. **Plan & Spec Before Mutating Code:** Before editing `src/`, confirm the scoped `spec.md`, requirement IDs (`REQ-*`), layer boundaries, and falsifiable acceptance oracle. Keep code edits blocked during planning until boundary decisions are resolved.
3. **Structured Machine-Readable Progress & Default-FAIL Criteria:** Multi-session milestones MUST track feature/requirement checklists in structured JSON (never fragile free-form checklists) where every criterion starts as `passes: false` and flips to `true` ONLY when linked to objective command/trace verification evidence.
4. **Incremental Single-Slice Commits & Clean Handoffs:** Deliver one narrow, reviewable vertical slice per PR (e.g., one Port contract + adapter + contract test suite). Before ending a session or rotating context, commit or record exact verified status, failing/open edge cases, and next entry point so a fresh-context session resumes with zero guesswork.
5. **Generator vs. Fresh-Context Evaluator Separation:** For consequential changes (authority, secrets, sandbox isolation, proxy policies, storage transactions, financial accounting), an independent fresh-context review (distinct from the authoring context) MUST inspect the diff, boundary compliance, negative-space/failure paths, and real execution traces—never relying solely on the authoring session's self-certification.
6. **Periodic Anti-Entropy & Doc-Gardening:** At the close of each delivery milestone, run a dedicated cleanup pass to remove dead code, consolidate duplicated helpers, split modules approaching the 350-LOC soft target, and verify zero broken doc links or stale specification references.

---

## 5. Day-1 Observability, Security Audit & Secret Hygiene (`ADR-14`)

- Operational telemetry MUST instrument traces and metrics directly via standard OpenTelemetry API/SDK (`foundation/telemetry.py`, following `gen_ai.*` Semantic Conventions and propagating W3C `traceparent` headers) alongside structured JSON logging (`structlog` + `contextvars`) binding `(instance_id, agent_id, shift_id, outbox_id, trace_id, span_id)` automatically across async boundaries—with zero custom observability port wrapper and zero telemetry writes into Core `StateStore` SQL tables.
- Prompt and raw tool-argument content capture (`gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.system_instructions`) MUST default to `OFF` (explicit opt-in only).
- A mandatory `scrub_secrets` processor MUST run at the front of every telemetry, logging, JSONL, and `audit_log` serialization path so credentials, `ShiftToken`s, and authorization headers can NEVER leak to stdout, stderr, OTLP exports, or database rows.
- Security and governance mutations MUST append to `audit_log` inside the same `UnitOfWork` transaction as the state change (and boundary denials synchronously before returning), carrying the active W3C `trace_id`; `StateStore` MUST NEVER expose `UPDATE` or `DELETE` methods on `audit_log`.
- `print()` in `src/sourdough/` is prohibited (enforced by `ruff` `T20`).
