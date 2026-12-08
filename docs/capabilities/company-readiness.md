# Company Readiness

**Purpose:** Before delegating high-autonomy or live external authority to AI employees, a company must verify that its operating environment—charter, verification checks, connectors, policies, budgets, and recovery controls—is actually ready to support unattended operation.

---

## Implemented Baseline (`main`)

Today, Sourdough provides four foundational deterministic readiness and liveness primitives at `$0`:

1. **Control Plane Process Liveness (`GET /healthz`):** Lightweight process liveness check (`HealthStatusDto(ok=True, service="sourdough-server")`, invoked by `sourdough health`) without querying backing storage. Use `GET /v1/admin/status` (`sourdough status`) to verify database reachability and live company state.
2. **Operational Status (`company.status` / `GET /v1/admin/status`):** Reports active instance identity, pause state, agent counts, work queue depth, and connector inventory.
3. **Repository Check Manifest (`/repo/.sourdough/checks.json`):** Declares deterministic repo checks executed inside an ephemeral read-only Plane 2 sandbox by Plane 1 (`SandboxBranchVerifier`) whenever `company.publish` merges a branch into `default_branch`.
4. **Proactive Gray-Failure Watchdog (`HealthWatchdog`):** Periodically inspects authoritative state and raises deduplicated alerts for five operational fault classes:
   - Dead-lettered or repeatedly failing inbox items;
   - Consecutive employee shift failures (`>= 3`);
   - Completed work items with unmerged branches;
   - Stalled `in_progress` work items past staleness thresholds;
   - Unanswered `needs_input` elicitations.

### Guarantees & Behavioral Boundaries

- All baseline checks execute deterministically inside Plane 1 (`$0` model cost).
- `HealthWatchdog` is strictly read-only over authoritative stores and never mutates runtime containers or company state directly.
- Repository checks run strictly from `default_branch:.sourdough/checks.json` (never from an unverified feature branch) so an employee cannot weaken checks in the same branch being verified.

---

## Target Evolution (Proposed RFC)

The full **Company Readiness Engine**—evaluating 8 domain-neutral organizational pillars across 5 gated maturity levels (`L1`–`L5`, `Level N-1 >= 80%` unlocks `Level N`), combining ~70% `$0` deterministic structural probes with ~30% prior-report-grounded semantic checks, enforcing a hard **L5 gate on `environment="live"` connector promotion** (with audited Board override), supporting Board custom criteria, and generating one-click remediation `WorkItem`s—is specified in **[RFC 04: Domain-Agnostic Validation, Governance, Company Readiness & Signals](../engineering/rfcs/04-validation-governance-readiness-and-signals.md)**.
