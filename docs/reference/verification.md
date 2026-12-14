# Mechanical Verification, CI/CD & Engineering Workflow

Sourdough enforces [`PRINCIPLES.md`](../../PRINCIPLES.md) through **automated mechanical gates**, not prose reminders or tribal memory. Concrete linter flags, compiler options, and formatter settings live **authoritatively in executable configs** (`pyproject.toml`, `apps/client/tsconfig.json`, `apps/client/biome.json`) and AST fitness suites—never duplicated line-by-line in documentation. Run `python -m scripts.verify --fast` (or `--all`) locally as the single pre-flight entry point, plus `python -m evals.run_evals --suite dev` for offline evals.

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
existing [learning stages](../agent-runtime/learning.md) and [workbench](../../evals/README.md).

## 1. Mapping `PRINCIPLES.md` #1–#8 to Six Mechanical Gates

| Verification Layer | Command / Suite | Principles Enforced | What It Proves Mechanically |
|---|---|---|---|
| **1. Strict Static & Schema Parity** | `ruff format --check`, `ruff check`, and `mypy --strict` (`src`, `external`, `tests`, `evals`, plus `scripts` in `scripts/verify.py`); `tsc --noEmit`, Biome, `check:yogurt`; `scripts/export_openapi.py --check` | #1, #2, #6 | Zero `Any`/unsound casts, zero floating promises, zero OpenAPI spec drift, bounded cyclomatic/branching/cognitive complexity, and Yogurt UI compliance. |
| **2. AST Architecture Fitness Guards** | `tests/unit/test_architecture.py` & `apps/client/src/__tests__/architecture.test.ts` | #1, #2, #3, #4, #5, #7 | Strict 6-layer acyclic DAG (`api -> company -> runtime -> security -> platform -> foundation`) plus zero intra-layer circular imports, zero upward cross-layer SQL writes (`platform`/`security`/`runtime` never writing higher-layer tables), SQLite drivers confined to `platform/db`, `subprocess` execution confined to `adapters/` with zero `shell=True`/`create_subprocess_shell`, external drivers confined to adapters behind the Six Swappable Ports, zero `typing.Any` or lint/type suppressions, zero direct wall-clock or `os.environ` reads in pure domain layers, zero mutable module globals, zero broad `contextlib.suppress`, exact integer `*_micros`/`*_bps`, glossary prefix parity, zero Core-to-deploy/billing/cloud-vendor imports, and zero `evals -> src` coupling. Every failure emits `<file>:<line>: [Principle #N] <violation> -> HOW TO FIX: <repair>`. |
| **3. SQLite WAL & Six-Port Contract Suites (`sourdough-contracts`)** | `tests/contracts/` | #1, #2, #4, #5 | Verifies the live SQLite 3.45+ WAL schema invariants owned by [`platform/storage.md`](../platform/storage.md#4-schema-evolution-archival--contract-verification) (`STRICT` tables, `foreign_keys = ON`, `WAL` + `synchronous = FULL`, exclusive `node.lock`, fixed-width 27-char canonical UTC timestamps & built-in `GLOB` `CHECK` constraints, partial active-device uniqueness, 4-column `budget_windows` PK with `scope_ref`, `external_actions` missing-amount `held`/`cancelled`/`failed` CHECK + separate `reconcile_proposal_id`, `secrets.status` [`pending \| active \| awaiting_rebind \| revoked`] CHECK, append-only `RAISE(ABORT)` triggers on `session_events` and `audit_log`, monotonic `isolation_scope` trigger, acyclic FKs, `company` singleton), plus identical behavioral contract compliance across every adapter for all **Six Swappable Infrastructure Ports** (`GitProvider` incl. three-dot merge-base `diff`, `BlobStore`, `RemoteTransport`, `SandboxProvider` incl. deterministic `profile_billing_factor`, `SecretStore`, `LlmGateway` incl. explicit loopback tool-less CLI containment contracts). Exported as an importable test package so external self-hosted and dedicated cloud-box repositories run the exact same contract suite in their own CI. |
| **4. Public-Boundary, Failure & Longevity Flows** | `tests/flows/` | #4, #5, #7 | Exercises real device-signed `/api/v1` HTTP/SSE routes (both direct and through an in-memory blind `E2EE` Relay test fixture) across normal, denied, concurrent, crash-recovery, and **7-day injected-clock unattended flows** defined in [`security/identity-and-secrets.md`](../security/identity-and-secrets.md), [`security/policy-and-audit.md`](../security/policy-and-audit.md), [`security/gateway.md`](../security/gateway.md), [`agent-runtime/sessions.md`](../agent-runtime/sessions.md), [`agent-runtime/sandbox.md`](../agent-runtime/sandbox.md), [`agent-runtime/memory.md`](../agent-runtime/memory.md), [`company-os/operating-model.md`](../company-os/operating-model.md), [`company-os/orchestration.md`](../company-os/orchestration.md), and [`company-os/experience.md`](../company-os/experience.md): host-operator `host.json` & loopback `/host/bootstrap-pair` lifecycle, empty-host `host_bootstrap_relay_url` bootstrap, `--execution-suspended` read/reconcile/export-only mode, plus paired-device `GET /api/v1/companies` discovery, Ed25519 domain-separated signing/nonce replay/PoP pairing/offline owner recovery & `/recovery-key/rotate`/signed interactive step-up guards (incl. `/resume`, privilege-widening `/agents`, governance `/undo`, `/workspace/restore`, financial `/reconcile`, `strategic_choice` approve, `owner` pairing invites), `Noise_NK`/`Noise_NKpsk2` pinned `E2EE` tunnel encryption, authenticated `sourdough-relay-register-v1`, optional standard OAuth 2.0 PKCE/Device-Code relay transport admission & blind-relay tamper rejection, `Company Pause` exhaustive containment matrix + incident-safe `POST /connectors/{id}/disable` (with attached secrets / `executing`/`unknown` actions) vs. guarded `DELETE /connectors/{id}`, company & per-agent daily/monthly profile-aware `not_before_at` budget reservation/deferral + sub-call-floor & consecutive-day burn anomalies + `PUT /policy` / `PATCH /agents/{id}` immediate resume, monthly autonomous financial cap & cross-day `unknown` connector circuit stop + `422 financial_amount_required`, per-agent quotas & `writable_path_globs`, lease- & pause-independent spend/receipt/landed-merge convergence, mid-turn Human Stop yields & `strategic_choice` anti-spam caps, `session_wait` wakeups & `active_duration_ms` shift-change rollover, `session_message` warm resume, `waiting_async` / stranded-task human steer wakeup, spinoff-chain (`origin_task_id`/`spinoff_depth`) & timer bounds, one-step `PATCH /tasks/{id}` handoff, production MicroVM/digest fail-closed startup, `Sandbox <-> BlobStore` data bridges & CBSE rejection, `memory/` `[EXPIRED]` deterministic Topic Index ordering, `Merge Gate` crash convergence (`Sourdough-Merge-Id`), immutable `head_commit_sha` ephemeral 3-way merge & disjoint-path fast-merge, latest active-peer diff-digest attestation (`reviewed_diff_digest_sha256` binding), `POST /tasks/{id}/cancel` landed-merge race convergence, honest 10-condition `Presence` & `GET /briefing` / `human-interrupt rate` projections, zero-noise pause-exempt outbound `Waiting on you` escalation dedup & failure anomaly, P3 learning auto-cancel & model-upgrade wakeup, `[Undo]` with `revert_reason` + `POST /workspace/restore`, and hardened portable bundle `export` (`declarative` + `snapshot`)/`import`/`move` (`409 company_exists`, non-owner escalation prevention, `awaiting_rebind` secret survival across sweeper runs, transient handle clearing). |
| **5. Two-Loop Agent Evals** | Loop 1 (`python -m evals.run_evals --suite dev`, `$0` deterministic) & Loop 2 (scheduled multi-trial real-model) | #7, #8 | **Loop 1 (`$0` offline):** Runs every code PR against deterministic loopback LLM/MCP fixtures verifying compaction, loop guards, 4 Human Stops, `workspace_blind` open-web isolation, `read_only` (`fresh_context`) clean-room critique isolation, `agentskills.io` validation, operational-taste restraint (`human-interrupt rate == 0` on reversible taste trade-offs and 100% stop rate on the 4 irreducible boundaries), and P3 learning `Tasks` + `[Undo]` with 100% reproducibility.<br>**Loop 2 (real-model capability):** Multi-trial evaluations over frontier models grading execution traces, operational-taste autonomy, and real-world verifiable outcomes—never builder self-attestation. |
| **6. Evergreen Docs & Repo Hygiene** | `.github/scripts/check_docs.py`, `gitleaks`, `actionlint`, `git diff --check` | #6, #8 | Zero broken internal links or `#anchors`, zero orphan docs, zero cloud-vendor names anywhere in Core docs, zero transient dated beta strings or preview dist-tags, fail-closed `storage.md` table-count & `system.md` port-count parity, banned drift FK & stale port regex checks (across both evergreen docs and RFCs), kebab-slug `Status: Proposed` RFC lifecycle, zero leaked credentials, clean formatting. |

---

## 2. Two-Stage CI/CD & Core -> Downstream Box Release Contract

Code and documentation flow strictly in **one direction (`Core -> Downstream Host`, never forked)**:

| Pipeline Stage | Trigger & Cost | Exact Mechanical Actions & Release Artifacts |
|---|---|---|
| **Core PR CI** *(This Repo)* | Every PR (`$0`, fast & deterministic) | Runs Gates 1, 2, 3 (in-process SQLite 3.45+ WAL + Six-Port contracts — zero external DB container needed!), 4, 5 (Loop 1 offline), and 6 unconditionally as required merge checks. |
| **Core Nightly / Pre-Release** *(This Repo)* | Scheduled nightly & pre-tag | Runs Gate 5 Loop 2 (multi-trial real-model capability & operational-taste restraint evals) plus multi-day simulated-clock longevity soak tests. |
| **Core Release CD** *(This Repo)* | SemVer tag (`vX.Y.Z`) | Publishes immutable versioned release artifacts from one commit: (1) `sourdough-core` + importable **`sourdough-contracts`** package, (2) single `sourdough-server` OCI container image (signed `@sha256:` digest + SBOM), and (3) frozen `openapi.json`—then dispatches a version-bump event to downstream host repositories. |
| **Downstream Host CD Contract** *(Separate Private Host Repo)* | Core version-bump PR & staging/prod deploy | Auto-opens Core bump PR -> runs **`sourdough-contracts`** against real 6-Port adapters + **`N-1` rolling-migration compatibility test** (previous server image against upgraded `state.db` schema) -> canary rollout on dedicated test boxes verifying `/readyz`, `E2EE` relay round-trip, continuous WAL PITR restore, & Zero-Content `OTLP` SLOs -> full promotion OR instant zero-DB-downgrade rollback to `N-1`. |

---

## 3. Tight Rails, High Creative Freedom (No Bureaucracy, No God-Files)

Aligned with [`PRINCIPLES.md`](../../PRINCIPLES.md), [`src/AGENTS.md`](../../src/AGENTS.md), and [`apps/client/AGENTS.md`](../../apps/client/AGENTS.md), Sourdough locks load-bearing invariants tightly while refusing dogmatic ceremony:
- **Enforced mechanically:** Genuine branching and complexity bounds (`C901 <= 10` & `PLR0912 <= 12` in `pyproject.toml`; cognitive complexity `<= 15` in `apps/client/biome.json`), strict 6-layer + intra-layer acyclic DAG and zero upward cross-layer SQL writes (`tests/unit/test_architecture.py`), small reviewable PR batches (`.github/scripts/check_pr_budget.py`), mandatory structured docstrings, and zero inline lint/type suppressions.
- **Refused explicitly:** Arbitrary low per-file line quotas (`< 200` LOC) or rigid line ceilings that shatter cohesive Deep Modules into shallow pass-through shard files (`*_ops.py`, `*_inputs.py`), permanent lint-debt ratchets (`*_ratchet.json`), and brittle unit tests mocking private helper internals or weakening assertions.

---

## 4. Spec-First Workflow & 1:1 Doc-Code-Test Parity

1. **Check the Governing Stack:** Every non-trivial change is audited top-down against [`TASTE.md`](../../TASTE.md) -> [`WHITEPAPER.md`](../../WHITEPAPER.md) -> [`PRINCIPLES.md`](../../PRINCIPLES.md) -> owning `docs/` specification.
2. **Propose Before Mutating Core Seams:** For changes that introduce or alter an architectural boundary, schema, or public contract, draft a concise RFC under [`docs/rfcs/`](../rfcs/README.md) with `- **Status:** Proposed`.
3. **Same-PR 1:1 Parity & RFC Fold-and-Delete:** When implementation lands, update the owning evergreen wiki pages under `docs/`, generated OpenAPI types, code, and boundary tests together in the same PR—and **delete the merged RFC file** so `docs/` always reflects living, verified truth with zero stale history.
4. **Canonical Vocabulary Parity:** Adding or renaming any first-class prefixed entity updates [`architecture/glossary.md`](../architecture/glossary.md), the central ID prefix registry, SQLite migrations, and OpenAPI schema in the same PR.
