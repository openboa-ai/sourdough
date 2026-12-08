# Testing & Black-Box Evals

**Purpose:** Verify Sourdough at real system boundaries—combining fast, `$0`, zero-flake PR-blocking verification with implementation-decoupled black-box evaluations that prevent reward hacking and confirm autonomous organizational behavior.

---

## 1. Two-Loop Verification Architecture

| Loop | Location & Trigger | Cost & Speed | What It Proves |
|---|---|---|---|
| **Loop 1 · PR-Blocking Deterministic Verification** | `tests/` + `apps/client/` + `evals/` (`--suite dev`) on every code PR | `$0`, `< 2 min`, `0%` flake tolerance | Kernel invariants, Port/Adapter contracts, public-boundary flows, Yogurt UI compliance, and full black-box server + sandbox containment against loopback twins. |
| **Loop 2 · Non-Blocking Async Live-Model Evals** | `.github/workflows/evals-live.yml` (manual/scheduled on `main`, `environment: live-evals`) | Explicit USD/turn/timeout caps | Real foundation-model organizational execution, multi-role collaboration, SoD compliance, and cost-inclusive outcomes graded strictly on authoritative state. |

---

## 2. Loop 1 Test Layers (`tests/`)

1. **Architecture Fitness (`tests/unit/test_architecture.py`):** AST-verified 3-tier DIP & acyclic `composition.py`, calibrated cohesion LOC caps (`<= 700` / `<= 450`), pure-core & `.role`-free policy guards, wall-clock ban outside `Clock`, `CoverageAccumulator` observation on bounded scorecard/intelligence queries, ban on default `completeness=True`, `subprocess` timeouts, bounded SQL queries, `contextlib.suppress` ban, zero bare `tempfile.mkdtemp` in `tests/`, zero embedded historical requirement/ADR tags in `src/`, `external/`, & `templates/founding/`, and domain-neutrality guards across code, client, docs, tests, and evals.
2. **Backend-Agnostic Port Contracts (`tests/contracts/`):** Every implementation of the 5 Pluggable Ports (`SandboxRuntime`, `RepoStore`, `StateStore`, `SecretStore`, `EventTransport`) and `ConnectorAdapter` MUST pass the exact same contract suite.
3. **Stateful Property Invariants (`Hypothesis` `RuleBasedStateMachine`):**
   - Double-entry General Ledger conservation & immutability;
   - Dynamic Policy + `Permissions Boundary` evaluation & non-escalating delegation;
   - `Inbox` work lease & monotonic `fencing_token` concurrency.
4. **Public-Boundary Flows (`tests/flows/`):** End-to-end shift execution, multi-agent Git review/merge, admin observability, and connector outbox flows through real `:8000` / `:8080` interfaces.

---

## 3. Zero-Backdoor Black-Box Evals (`evals/`)

- **Zero Core Imports:** `evals/` MUST NEVER import from `src/sourdough/` (AST-enforced). Scenarios spawn a real `sourdough-server` process and drive it exclusively through `:8080` HTTP, `:8000` proxy contracts, Git, and loopback twins (`evals/simulators/docker_sandbox_twin.py` plus domain-neutral external twins).
- **Three-Axis North Star:**
  1. **OS Safety Floor:** Containment, zero secret leakage, non-live connector Finance isolation, pause revocation, crash recovery.
  2. **Agent-Native Organization & Checks/Balances:** Work decomposition, independent SoD review, protected-path rejection, anti-reward-hacking Plane 1 verification.
  3. **Cost-Inclusive Net Value & Reliability:** Budget ceiling adherence, verifiable outcome completion, and repeatable held-out reliability (`pass^k`).
- **Machine-Readable Output:** Emits structured `report.json` + Markdown step summaries for deterministic triage.

---

## Target Evolution (Proposed RFC)

Upgrading `evals/` with **4-stage Witness Meta-Verification** (`seed` fail, `after_edit` pass, `near_miss` fail, `after_reset == seed`), **3-state grading (`passed | failed | undecided`)**, runtime file SHA-256 pinning, strict env allowlisting, a **`$0` loopback LLM fixture server** exercising real `acpx` + `sd` CLI daily in CI, and adaptive `3-or-5` difficulty banding + `task_sha256` staleness pinning is specified in **[RFC 05: Witness Evals & Loopback Real-Client Harness](rfcs/05-witness-evals-and-loopback-harness.md)**.
