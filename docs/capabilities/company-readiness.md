# Company Readiness

**Purpose:** Before delegating high-autonomy or live external authority to AI employees, a company must verify that its operating environment—charter, verification checks, connectors, policies, budgets, memory, work discipline, and runtime—is objectively ready to support unattended operation.

---

## 1. Foundational Liveness & Watchdog Primitives (`$0`)

1. **Control Plane Process Liveness (`GET /healthz`):** Lightweight process liveness check (`HealthStatusDto(ok=True, service="sourdough-server")`, invoked by `sourdough health`) without querying backing storage. Use `GET /v1/admin/status` (`sourdough status`) to verify database reachability and live company state.
2. **Operational Status (`company.status` / `GET /v1/admin/status`):** Reports active instance identity, pause state, agent counts, work queue depth, and connector inventory.
3. **Repository Check Manifest (`/repo/.sourdough/checks.json`):** Declares deterministic repo checks executed inside an ephemeral read-only Plane 2 sandbox by Plane 1 (`SandboxBranchVerifier`) whenever `company.publish` merges a branch into `default_branch`.
4. **Proactive Gray-Failure Watchdog (`HealthWatchdog`):** Periodically inspects authoritative state at `$0` and upserts deduplicated alerts into Core table `operational_signals(category='alert')` (`severity='danger'` for dead-lettered inbox items and consecutive shift failures `>= 3`; `severity='warning'` for unmerged `done` work branches, stalled `in_progress` items, and unanswered `needs_input` elicitations).

---

## 2. Company Readiness Engine (`company/intelligence/readiness.py`)

Invoked via Core action `company.readiness` or `:8080 GET /v1/admin/readiness`, the **Company Readiness Engine** evaluates organizational readiness across **8 domain-neutral pillars** and **5 strictly gated maturity levels**:

### Eight Domain-Neutral Pillars
| Pillar ID | Domain |
|---|---|
| `charter_authority` | Charter, Authority & Protected Boundaries |
| `verification_review` | Verification & Independent Review Gates |
| `connector_egress` | Connector & Egress Hygiene |
| `observability_health` | Observability, Health & Alerting |
| `economics_budgets` | Economics, Budgets & External Pace Controls |
| `memory_skills` | Institutional Memory & Skill Hygiene |
| `work_discipline` | Work Discovery, Decomposition & Validation Discipline |
| `runtime_portability` | Runtime & Portability Sovereignty |

### Five Strictly Gated Maturity Levels (`L1`–`L5`)
Unlocking `Level N` requires `Level N-1` unlocked AND `score(Level N) >= 80%` (computed as `passed / (passed + failed)`, excluding `skipped` checks), plus **zero failing `danger` blockers across core checks** to unlock `L5`:

| Level | Label | Operational Meaning |
|---|---|---|
| `L1` | **Bootstrapped** | `CHARTER.md`, active executive team, initialized Git repo, and seeded IAM policies exist. |
| `L2` | **Sandboxed** | Plane 2 sandbox isolation hardened, protected paths valid, daily USD/token budgets active, non-ephemeral `SecretStore`, safe active connector egress. |
| `L3` | **Standardized** *(24/7 unattended floor)* | `.sourdough/checks.json` configured, every active employee has `AGENTS.md` and scoped grant bindings, zero open `danger` signals/dead letters, bounded shift/loop/review caps. |
| `L4` | **Optimized** *(multi-day autonomous missions)* | `require_verification_for_merge=true`, balanced double-entry ledger chart, `MEMORY.md`/`SKILL.md` committed, validation specs/outcomes or `>= 80%` shift reliability, clean connector outbox. |
| `L5` | **Live-Ready** | Explicit `company.external_effect_policy` and `target_binding` governance (`external_effect_policy_and_bindings_explicit`), held-out `.sourdough/oracles/**` or passed Plane 1 validation receipt, active connector rate/circuit limits and strict egress enforced, zero open alert/friction signals or pauses, rate cards/shift reliability verified. |

### Hybrid Low-Variance Evaluation, Custom Criteria & Assign Readiness Fix
- **Deterministic + Prior-Grounded Semantic Evaluation:** Combines **24 `$0` deterministic structural probes** (`0.0%` variance) from SQLite, Git, `RuntimeConfig`, connectors, and sandbox health with **8 semantic checks** (`passed | failed | skipped`, scoped `company | entity`). Semantic checks remain `skipped` at `$0` unless a lightweight `ReadinessSemanticGrader` is configured; when configured, the grader receives the immediately preceding saved Readiness report loaded from `artifacts(kind='report', metadata.report_type='company_readiness')` to constrain run-to-run variance and fails closed to `skipped` on error.
- **Separate Board Custom Criteria (`/repo/.sourdough/readiness_criteria.json`):** Operators may define custom `repo_file_exists`, `config_equals`, `state_metric`, or `semantic_prompt` criteria. Custom criteria return in a separate `custom_criteria` / `custom_summary` payload and NEVER alter core `L1`–`L5` levels or the live-connector gate.
- **One-Click Assign Readiness Fix (`POST /v1/admin/readiness/assign-fix`):** Converts any currently failing `check_id` into an idempotent remediation `WorkItem` (`idempotency_key="readiness-fix:<check_id>"`) assigned to the executive lead (or requested assignee) and audited synchronously in `audit_log`.

---

## 3. Hard `L5` Dual Irreversible-Privilege Promotion Gate

`ReadinessService` enforces a dual Readiness `L5` hard gate before persisting two irreversible privilege promotions:

1. **Authoritative Ledger Connector Gate (`ReadinessService.enforce_authoritative_connector_gate`):** Registering a connector with `ledger_authority="authoritative"` (`POST /v1/admin/connectors`) or promoting an existing non-authoritative connector to `ledger_authority="authoritative"` (`PATCH /v1/admin/connectors/{name}`).
2. **Autonomous External/Financial Effect Policy Gate (`ReadinessService.enforce_autonomous_effect_policy_gate`):** Elevating `company.external_effect_policy.external_commit` or `company.external_effect_policy.financial_commit` to `"allow"` (unattended autonomous execution without per-call approval) via `PATCH /v1/admin/config` or an approved `config.stage_patch` request.

Both gates enforce identical fail-closed semantics:

- At Readiness **`L5`**: succeeds cleanly with no override required.
- Below Readiness **`L5`**: fails closed with **`409 precondition_failed`** listing the current level and failing checks (evaluated after `base_hash` CAS verification on config patches so stale patches never write override records).
- **Explicit Board Override:** Overridable ONLY by an authorized Board principal (`is_board_actor`) supplying `override_readiness_gate=true` and a non-empty `override_reason` (`>= 5` chars; non-Board rejected `403`, missing/short reason rejected `422`). Override flags are stripped before storing `config_json` and atomically write both an immutable `audit_log` row (`connector.authoritative_readiness_override` or `config.effect_policy_readiness_override`) and an `operational_signals(category='readiness', severity='warning')` signal.

See **[D-14](../engineering/decisions/D-14-readiness-effectiveness-rsi.md)** for full decision rationale.
