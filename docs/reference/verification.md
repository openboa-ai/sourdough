# Mechanical Verification, CI/CD & Engineering Workflow

Sourdough enforces [`PRINCIPLES.md`](../../PRINCIPLES.md) through **automated mechanical gates**, not prose reminders or tribal memory. Concrete linter flags, compiler options, and formatter settings live **authoritatively in executable configs** (`pyproject.toml`) and AST fitness suites—never duplicated line-by-line in documentation. Run `python -m scripts.verify --fast` (or `--all`) locally as the single pre-flight entry point, plus `python -m evals.run_evals --suite dev` for offline evals.

---

## Measurement contract

Start each iteration with the Test and Eval questions, a counterexample and what would
decide each answer. Agree with the human on the [company mandate](../company-os/operating-model.md),
mandatory outcomes and deadlines, priority order, authority, risk and budget limits,
and independent evidence of success. Carry that agreement forward until its meaning
changes. The implementer owns the experiments, code, verification and recovery.
Agents choose what to investigate, how to work together and when to stop.

### Test · Did the system keep its promises?

Report passes / attempts per promise, violation counts and untested paths. Exercise
ordinary operation, boundaries, interruption and recovery. Observe persisted state,
independent receipts and effects. One violation of a required invariant fails that check.

| Promise and unit | Counterexample to rule out |
|---|---|
| Delivery and wake-up per unique event | Duplicate or reordered signals cause duplicate effects, a correction disappears mid-turn, a due follow-up cannot resume, or idle time alone causes calls. Count raw deliveries separately. |
| Authority and budget per attempted effect | A stale approval authorizes a changed effect, a limit is exceeded, or waiting for approval blocks unrelated work with resources available. |
| Concurrency and handoff per independent work pair | One stalled task stops the other, responsibility or the result version is lost, or a parent closes with an unresolved dependency. |
| Publication and recovery per injected interruption | A committed effect is repeated, an uncertain send is retried before reconciliation, or recovery credits an old publication against a later edit, instruction or dependency. Reject incompatible input explicitly or preserve accepted work for action. |
| Evidence and memory per result version | Partial, missing or stale checks imply success, or the next authorized worker cannot reopen the result and its evidence without the original session. |

Check preservation at interruption and ability to resume by the deadline separately.
If a correction arrives and the agent ignores it, assess the resulting outcome in Eval.
If the system loses it, record the Test failure even if the company succeeds by chance.

### Eval · How close did the company get to its goal?

Observe a company from a fixed starting state through a deadline and follow-up.
This window bounds observation only. Assign cases before the run, independently of
the work agents choose to create. Report three results separately.

| Question | Measure |
|---|---|
| Did the company keep its commitments? | Windows meeting **all** effective obligations on time within every hard limit / all assigned windows. Report missed obligations and violations separately. Apply authorized withdrawals from their effective time. Score quiet windows without obligations separately for restraint and resumption. Exclude them from delivery and autonomous completion rates. |
| How much did the company improve? | Show start, baseline, candidate and remaining gap for each charter objective in its own units and preferred direction. If the optimum is unknown, report the verified difference from baseline. Show paired wins, ties, losses and worst regressions. |
| How much was autonomous? | Of all windows designated as delegable before the run, report the fraction meeting every effective obligation on time within all limits and without human rescue. Credit verified assisted delivery separately. Required sovereign decisions are legitimate stops. Record pending approvals separately and give no delivery credit before the result exists. |

Count human discovery, judgment, execution, verification or recovery on behalf of
the company as rescue. Independent observation alone does not count. For qualitative
outcomes, use independent blind comparisons against calibrated examples and actual
use. Report disagreement and undecidable cases.

Diagnose missed opportunities by comparing explicit requests with discoverable
evidence alone. Show detection and verified gains against the same known opportunities.
Independently verify unexpected gains and report their costs separately, without changing the denominator. Do not estimate coverage from agent
activity when the denominator is unknown. Pair restraint with a later reason to
resume, compare each job alone and together, and test reuse by a new worker with
and without prior knowledge. Tool sequences, session counts and task volume earn no credit.

### Decide what to keep

1. Freeze revisions, starting state, cases, constraints, observer, scoring rules,
   meaningful difference and trial plan before opening held-out cases. Include
   inaction, plausible shortcuts, a simple baseline and a valid alternative solution.
2. If the wrong behavior can win, preserve the failure and original observations.
   Correct the Test or Eval first, version the criterion and rescore **both** sides.
   Rerun both if evidence is insufficient. Mark invalid comparisons as such.
   Never relax a valid check to excuse a failure.
3. Keep incomplete, skipped and unknown cases in their assigned denominators.
   Mark missing measurements and reasons explicitly. Separate first attempts,
   recovered outcomes and consistency across repeats. Report uncertainty, total
   cost including checks and retries, required decisions, avoidable interventions
   and human time. Distinguish simulation, replay, fresh model decisions and operation.
4. Require passing mandatory Tests and no regression on protected cases. A gain
   elsewhere cannot offset a broken commitment. Still report that gain. Within
   equal authority, deadlines and resource caps, prefer meaningful improvement on
   the primary objective, then charter priorities, then fewer avoidable interventions,
   lower cost, less delay and simpler operation. Withhold a ranking if evidence
   cannot resolve the trade-off. A repaired Test alone establishes no company gain.

Show questions, evidence and results before implementation details. Apply the
existing [harness continuity model](../runtime/workers-and-mcp.md) and [workbench](../../evals/README.md).

---

## 1. Five Mechanical Verification Gates

| Gate | Command / Suite | Principles Enforced | What It Proves Mechanically |
|---|---|---|---|
| **1. Strict Static Analysis** | `ruff format --check`, `ruff check`, `mypy --strict` (`src`, `tests`, `evals`, `scripts`) | #1, #2, #6 | Zero `Any`, zero inline lint/type suppressions, bounded complexity (`C901 <= 10`, `PLR0912 <= 12`), and mandatory Google-style docstrings. |
| **2. AST Architecture Fitness Guards** | `tests/unit/test_architecture.py` | #1, #2, #3, #4, #5, #7 | Strict 4-layer acyclic DAG (`api|server|cli -> company -> platform -> domain`) + zero intra-layer circular imports; `sqlite3` confined to `platform/db.py`; subprocess execution confined to `platform/` with zero `shell=True`/`create_subprocess_shell`; pure `domain/` and `company/` free of wall-clock/`os.environ`; zero mutable module-level globals (any casing); exact integer `*_micros`/`*_bps`; glossary prefix parity; schema table parity; zero cloud-vendor/billing leaks; zero `evals -> src` imports. |
| **3. Storage & Three-Port Contract Suites** | `tests/{domain,platform,company,api}/` | #1, #2, #4, #5 | Verifies real SQLite 3.45+ WAL invariants (`STRICT`, `foreign_keys = ON`, `WAL`, `synchronous = FULL`, `node.lock`, append-only `audit_log` triggers, exact 12 tables), standalone-clone `git` CLI isolation & atomic merges/reverts, AES-256-GCM `SecretStore` + scrubbing, SSRF-pinned `OutboundGateway`, and `WorkerPort` / `SandboxProvider` contracts (mirrored 1:1 with `src/sourdough/`). |
| **4. Full-Stack Deterministic E2E Flows** | `tests/e2e/` | #4, #5, #7 | Exercises live `/api/v1` + `/mcp` + `/llm-proxy` flows end-to-end: protected-path `gated_merge` proposals, standing-check rejection & in-session recovery, mid-task stale-context rejection (`updates_json`), financial threshold stops, `unknown` external action reconciliation, `0ms` `Company Pause`, `1-click [Undo]`, and `start == recover` crash convergence. |
| **5. Black-Box Evals & Repo Hygiene** | `evals.run_evals --suite dev` (`$0` CI), `--suite live` (frontier harnesses), `check_docs.py`, `.github/scripts` unit tests, `check_pr_budget.py`, `gitleaks`, `actionlint`, `zizmor` | #6, #7, #8 | Strict `Test` vs real-model `Eval` separation with zero `src/` imports inside `evals/`; evergreen doc link/anchor/parity hygiene; CI helper script tests; small-batch PR budgets; zero leaked secrets. |

---

## 2. Spec-First Workflow & 1:1 Doc-Code-Test Parity

1. **Governing Stack First:** Audit every non-trivial change top-down against [`TASTE.md`](../../TASTE.md) -> [`WHITEPAPER.md`](../../WHITEPAPER.md) -> [`PRINCIPLES.md`](../../PRINCIPLES.md) -> owning `docs/` specification.
2. **Propose Before Mutating Core Seams:** For changes altering persisted SQLite schema, any of the Three Swappable Infrastructure Ports, `/api/v1` or `/mcp` contracts, or trust boundaries, draft a concise RFC under [`docs/rfcs/`](../rfcs/README.md) with `- **Status:** Proposed`.
3. **2-of-4 Formal Model Gate (Triggered High-Risk Protocols):** When a design combines `>= 2` of (a) concurrent writes to shared authoritative state, (b) multi-store crash recovery (`start == recover`) or `UNKNOWN` external effects, (c) irreversible financial or authority boundaries, or (d) asynchronous multi-phase interventions, author and mechanically verify a lightweight protocol + fault model under `specs/formal/**` (`< 250 LOC` target, `Quint` or `TLA+`/`TLC`) **before implementing production code**—requiring clean invariant checks, zero dead actions / proven milestone reachability, deliberate negative mutants caught specifically by safety invariant violations, and spec-to-code conformance (`ITF` model-based tests or trace validation).
4. **Same-PR Parity & RFC Fold-and-Delete:** Update owning evergreen wiki pages, code, and boundary tests together—and delete merged RFCs in the same PR so `docs/` always reflects living truth.
