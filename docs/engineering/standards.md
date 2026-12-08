# Engineering Standards

This document defines Sourdough's Tier 2 code-level architecture principles, mechanical CI gates, dual engineering discipline, and proportionality guardrails.

---

## 1. Core Engineering Principles

1. **Strict 3-Tier Acyclic DIP:** Follow [Package Topology](package-topology.md) without exception.
2. **Functional Core, Imperative Shell:** Pure domain decisions (Policy Engine, `Operational Pause`, double-entry ledger conservation, monotonic `fencing_token`, event topic matching, Git `pre-receive` path rules) MUST perform zero I/O and take injected `Clock`/`IdGenerator` protocols.
3. **Bounded-Context `UnitOfWork`:** All persistence lives behind Store Protocols in `foundation/contracts/state.py` (`BEGIN IMMEDIATE` writes; `BEGIN DEFERRED`/`READ ONLY` reads). All network, sandbox, Git, connector, and model I/O MUST run strictly **outside** `with uow:`.
4. **Deep Cohesive Modules & Thin Adapters:** Keep domain invariants centralized in one authoritative owner; keep port drivers (`runtime/*`, `external/*`, `agent/adapters/*`) as thin, stateless protocol translators.
5. **Parse at the Boundary, Type Strictly Inside:** Parse untrusted edge payloads once with Pydantic v2; pass frozen typed dataclasses, typed IDs, and 64-bit integer minor units internally—never `float` for currency and never untyped `dict[str, Any]` across internal boundaries. Use Discriminated Unions + `match/case` + `typing.assert_never` for finite state machines.
6. **Explicit Constructor Wiring & Bounded Everything:** Wire dependencies once in the Composition Root via constructor injection—zero mutable module globals or service locators. Bound every loop, queue, batch, retry, timeout, HTTP body, and output buffer with an explicit named constant.

---

## 2. Mechanical CI Gates (Four Code Gates + Unconditional Doc Gate)

| Gate | Tool | Enforced Rules |
|---|---|---|
| **0. Evergreen Doc Hygiene (Always-On)** | `.github/scripts/check_docs.py` | Runs unconditionally on every PR (including docs-only PRs): zero broken Markdown links/anchors, zero chronological scaffold/leak tokens, valid RFC lifecycle headers, and live AST parity on documented core table & action counts. |
| **1. Format, Lint & Complexity** | `ruff` | `ruff format --check` and `ruff check` (`E`, `F`, `I`, `UP`, `B`, `SIM`, `TRY`, `RUF`, `T20`) plus complexity ceilings (`C901 <= 10`, `PLR0912 <= 12`, `PLR0913 <= 8`, `PLR0915 <= 50`). |
| **2. Strict Static Typing** | `mypy --strict` + `py.typed` | Zero implicit `Any` on public boundaries; exhaustive `assert_never` checks on disposition unions. |
| **3. AST Architecture Guard** | `tests/unit/test_architecture.py` | 3-tier DIP & acyclic `composition.py` rules, pure-core `print()` ban, `.role`-free policy modules (`company/governance/policy*.py`), wall-clock ban outside `Clock` across `company/` & `agent/`, `CoverageAccumulator` observation required on bounded scorecard/intelligence queries, ban on default `completeness=True`, zero broad `contextlib.suppress(Exception\|BaseException)`, mandatory `timeout=` on `subprocess.*`, mandatory `.limit(...)` on multi-row `sa.select(...)`, zero bare `tempfile.mkdtemp(` in `tests/`, zero embedded historical requirement/ADR tags in `src/`, `external/`, & `templates/founding/`, domain-neutrality token guard across code/client/docs/tests/evals, and calibrated cohesion size guardrails (`<= 700` LOC standard / `<= 450` LOC adapter, `SCOPED_LOC_EXCEPTIONS`). |
| **4. Contract-, Boundary- & Invariant-First Tests** | `pytest` + `hypothesis` | Offline `$0` unit & public-boundary flow suites (`tests/unit/`, `tests/flows/`), backend-agnostic Port & Connector contract suites (`tests/contracts/`), and stateful `Hypothesis` property machines (Ledger conservation, Policy/Delegation non-escalation, Inbox Lease/Fencing). |

---

## 3. Dual Discipline: Deterministic Core vs. Non-Deterministic Frontier

| Dimension | Zone A · Deterministic Core | Zone B · Non-Deterministic Frontier |
|---|---|---|
| **Subsystems** | Policy Engine, Pause, Inbox/Fencing, Timers, EventRouter, Ledger, `ActionGateway`, `ConnectorService`, `StateStore`, `RuntimeConfig`, `SecretStore`, Git Proxy `pre-receive`, `SandboxPolicy` | ACP harnesses (`acpx`), employee desks (`/repo/agents/<id>/`), operational judgment, Dreaming consolidation shifts, external service replies |
| **Correctness** | Identical inputs MUST yield identical outputs; any deviation is a defect. | Reasoning paths may vary; correctness is defined by authoritative DB, Git, and external post-conditions. |
| **Verification** | PR-blocking `$0` suites (`tests/`, `apps/client/`, offline `evals/`, `0%` flake tolerance). | Loop 1 deterministic `$0` twins on every PR; Loop 2 bounded async live-model `evals/` off the PR critical path. |

---

## 4. Cohesion Guardrails & Proportionality

- **Cohesion Over Arbitrary Line Splitting:** Calibrated module size ceilings (`<= 700` LOC standard / `<= 450` LOC thin adapter in `tests/unit/test_architecture.py`) guard against incohesive god modules—they MUST NEVER be satisfied by slicing one cohesive state machine into shallow pass-through wrappers (`*_ops.py` / `*_inputs.py`).
- **Deliberately Omitted Ceremony:**
  - No static-memory/zero-allocation restrictions (Plane 1 is a bounded Python control plane, not a hard real-time kernel).
  - No multi-region distributed consensus across Plane 1 stores (`1 Instance = 1 Company` uses a single transactional `StateStore` with monotonic fencing tokens).
  - No heavyweight runtime DI containers (explicit Composition Root wiring + stdlib `entry_points` suffices).
- **Scoped Exception Protocol (`SCOPED_LOC_EXCEPTIONS`):** Any temporary module-size exception MUST declare four non-empty fields enforced fail-closed by `test_architecture.py`: bounded `max_loc`, technical rationale, compensating safety control, and concrete expiry/burn-down trigger.
