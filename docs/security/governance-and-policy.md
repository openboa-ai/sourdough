# Governance & Policy

**Purpose:** Express fine-grained, dynamic organizational authority without hardcoded role enums—guaranteeing mathematically that delegated employees can never escalate privileges beyond their own ceiling or company guardrails.

---

## 1. Pure Six-Step Monotonic Policy Evaluator (`company/governance/policy.py`)

Authorization is evaluated in a pure, side-effect-free function (zero I/O, zero wall-clock reads) over `policies`, `policy_statements` (`effect IN ('allow', 'deny', 'require_approval')`), and `policy_bindings` with strict monotonic precedence **`deny > require_approval > allow > default_deny`**:

1. **Company Guardrail Deny:** If `action` matches `config.company.denied_actions`, **DENY**.
2. **Company External Effect Policy Guardrail (`company.external_effect_policy`):** For `connector.<name>.<action>` and `connector.view` (`effect_class="read"`), Plane 1 resolves the OS-owned `effect_class` (`read | internal_write | external_commit | financial_commit`; unclassified mutating actions fail closed to `external_commit`) and checks `config.company.external_effect_policy[effect_class]` for non-Board actors:
   - `"deny"` -> immediate **DENY** (`company_guardrail_effect_denied`).
   - `"require_approval"` -> NEVER elevates a zero-grant actor; after explicit deny, boundary, and grant checks succeed, forces `REQUIRE_APPROVAL` unless a valid single-use `approval_requests` receipt matches.
   - `"allow"` -> normal evaluation continues.
3. **Explicit Statement Deny:** If any active (`revoked_at_ns IS NULL`, unexpired) binding has a matching `effect = 'deny'` statement (matching action, resource, and ABAC `condition_json`), **DENY**.
4. **Permissions Boundary Intersection:** If the actor holds one or more active `binding_kind = 'boundary'` bindings, **every** active boundary MUST match with `allow` or `require_approval` for `(action, resource, context)`—otherwise **DENY**.
5. **Standing / Time-Bounded Grant:** At least one active `binding_kind = 'grant'` binding MUST match `(action, resource, context)` with `allow` or `require_approval`—otherwise **default DENY** (zero-grant actors can never initiate approval requests).
6. **Approval Gate (`require_approval`):** If `company.external_effect_policy` or any matching active boundary or grant requires approval and no valid single-use approved `approval_requests` row matches `(actor_id, action, resource, args_hash)`, return **`REQUIRE_APPROVAL`**; otherwise **ALLOW**.

### ABAC Conditions (`condition_json`) & Partial-Eval Discovery
- Supports structured equality/membership predicates including `effect_class` (`read`, `internal_write`, `external_commit`, `financial_commit`), `ledger_authority` (`none`, `simulated`, `authoritative`), and `is_self` (e.g., allowing an employee to manage only their own timers or inspect their own scorecard).
- `can_action_possibly_be_allowed()` evaluates `ActionCandidate(action, resource, context)` with `external_effect_policy`, `company_denied_actions`, `binding.resource_scope`, `stmt.resource_pattern`, and known `condition_json` keys uniformly across `/v1/actions`, `sd describe`, `connector.list`, and Layer 1 prompt rendering. Actions whose `effect_class` is `"deny"` under `external_effect_policy` are hidden, while `"require_approval"` actions remain discoverable for employees holding grants so they can initiate approvals.
- Every boundary denial is appended synchronously to `audit_log` with the active W3C `trace_id`.

---

## 2. Mathematical Non-Escalating Delegation & Dual-Control Approvals

When an executive employee creates policies (`policy.upsert`) or attaches bindings (`policy.binding`) to a subordinate:

- Every granted statement's `(action_pattern, resource_pattern, condition_json)` MUST be a proven subset of the delegator's own effective allowed authority (intersected with the delegator's `Permissions Boundary` and company `denied_actions`).
- A delegator holding only `require_approval` CANNOT delegate unconditional `allow` (delegating `allow` requires delegator `allow`; delegating `require_approval` is permitted when delegator holds `allow` or `require_approval`).
- Non-Board actors can NEVER delegate company-denied actions, NEVER overwrite Board-owned policies, and NEVER grant authoritative-ledger connector access they do not hold.
- Founding CEO policies separate `founding-ceo-policy` (granting `connector.list` and `ledger_authority IN ('none', 'simulated')` `connector.*`) from `founding-ceo-boundary` (`connector.*` ceiling) so CEO can delegate non-authoritative connectors autonomously (bounded by `company.external_effect_policy`) while keeping `authoritative` ledger connectors strictly Board-gated.

### `approval_requests` & Non-Blocking Secret-Safe Execution Split (`company/governance/approvals.py`)
- Requests persist in Core table `approval_requests` with deterministic `args_hash = sha256(canonical_json({action, resource, args}))` and scrubbed `args_redacted_json`. Self-approval is always denied (`403`), and non-Board approvers must hold unconditional effective `allow` authority for `(action, resource)` without exceeding their own boundary.
- **Local Secret-Free Core Actions (`config.stage_patch`, `agent.hire`, `agent.update`, `policy.upsert`, `policy.binding`):** Persist canonical secret-free `payload_json` and execute atomically under CAS inside `POST /v1/admin/approvals/{approval_id}/decide` -> `status='executed'` (or `status='failed'` on stale `base_hash`/error). `config.stage_patch` validates patches against `RuntimeConfig`, rejects `__SOURDOUGH_REDACTED__` and raw secrets, and produces a structured diff `preview_json`.
- **External Connector Actions (`connector.<name>.*`):** Always store `payload_json=NULL` (never persisting raw secrets or blocking Board HTTP). Approval sets `status='approved'` and wakes the requester via `approval.decided`; on re-invocation, `ActionGateway` validates `(actor_id, action, resource, args_hash)` and atomically stamps single-use `consumed_at_ns` (`WHERE consumed_at_ns IS NULL AND status='approved'`) to prevent replay.

---

## 3. Two-Direction Managed Controls, Testable Policy Rules & Protected Paths

- **Two-Direction Managed Controls (`foundation/managed_controls.py`, `company/governance/managed_controls.py`):** Explicitly separates **Top-Down Hard Controls** (`denied_actions`, `external_effect_policy` with monotonic rank `deny < require_approval < allow`, `boundary`, `protected_paths`, `budgets.company_*`, `sandbox`, `pace_caps`, `require_verification_for_merge` — strictly non-weakening) from **Bottom-Up Operating Defaults** (`execution_profile`, `reasoning_effort`, `max_turns`, `dreaming_cadence` — clamped by active Hard Controls).
- **Testable Policy Rules in `pre-receive`:** Repository files under `/repo/.sourdough/policies/*.json` declare policy statements plus inline `expect_allow` / `expect_deny` / `expect_require_approval` assertions. Plane 1's `pre-receive` gate evaluates all inline assertions and rejects pushes that fail any assertion or attempt to weaken Hard Controls.
- **Protected Repository Paths:** `.sourdough/protected_paths.json` plus mandatory built-in defaults (`CHARTER.md`, `.sourdough/checks.json`, `.sourdough/protected_paths.json`, `.sourdough/oracles/**`) require explicit Board merge authority (`pre-receive` + `company.publish` + `LocalGitRepoStore` `repo_write_lock`).
- **Config Mutations:** `PATCH /v1/admin/config` uses SHA-256 `base_hash` CAS + RFC 7396 Merge Patch with explicit `replace_paths` and is restricted strictly to `:8080` Board actors; employees propose changes safely via `config.stage_patch`.
- **Readiness L5 Dual Irreversible-Privilege Gate:** Registering or promoting a connector to `ledger_authority="authoritative"`, OR elevating `company.external_effect_policy.{external_commit, financial_commit}` to `"allow"` (via `PATCH /v1/admin/config` or staged `config.stage_patch`), fails closed (`409 precondition_failed`) below Readiness `L5` unless an authorized Board principal supplies `override_readiness_gate=true` and `override_reason` (`>= 5` chars), synchronously writing `audit_log` (`connector.authoritative_readiness_override` or `config.effect_policy_readiness_override`) and `operational_signals(category='readiness')` (see [Company Readiness](../capabilities/company-readiness.md) and [D-14](../engineering/decisions/D-14-readiness-effectiveness-rsi.md)).
