# Governance & Policy

**Purpose:** Express fine-grained, dynamic organizational authority without hardcoded role enums—guaranteeing mathematically that delegated employees can never escalate privileges beyond their own ceiling or company guardrails.

---

## 1. Pure Five-Step Policy Evaluator (`company/governance/policy.py`)

Authorization is evaluated in a pure, side-effect-free function (zero I/O, zero wall-clock reads) over three core tables (`policies`, `policy_statements`, `policy_bindings`):

1. **Company Guardrail Deny:** If `action` matches `config.company.denied_actions`, **DENY**.
2. **Company Live-Connector Guardrail:** If `action` targets a connector with `environment == "live"` and `config.company.allow_live_connectors` is `false` (and actor is not Board), **DENY**.
3. **Explicit Statement Deny:** If any active (`revoked_at_ns IS NULL`, unexpired) binding has a matching `effect = 'deny'` statement (matching action, resource, and ABAC `condition_json`), **DENY**.
4. **Permissions Boundary Intersection:** If the actor holds one or more active `binding_kind = 'boundary'` bindings, **every** active boundary MUST explicitly allow the `(action, resource, context)` tuple—otherwise **DENY**.
5. **Standing / Time-Bounded Grant:** At least one active `binding_kind = 'grant'` binding MUST match `(action, resource, context)`—otherwise **default DENY**.

### ABAC Conditions (`condition_json`) & Partial-Eval Discovery
- Supports structured equality/membership predicates including `env` (`sandbox`, `test`, `live`) and `is_self` (e.g., allowing an employee to manage only their own timers or inspect their own scorecard).
- `can_action_possibly_be_allowed()` evaluates `ActionCandidate(action, resource, context)` with `allow_live_connectors`, `company_denied_actions`, `binding.resource_scope`, `stmt.resource_pattern`, and known `condition_json` keys uniformly across `/v1/actions`, `sd describe`, `connector.list`, and Layer 1 prompt rendering.
- Every boundary denial is appended synchronously to `audit_log` with the active W3C `trace_id`.

---

## 2. Mathematical Non-Escalating Delegation (`company/governance/policy.py`)

When an executive employee creates policies (`policy.upsert`) or attaches bindings (`policy.binding`) to a subordinate:

- Every granted statement's `(action_pattern, resource_pattern, condition_json)` MUST be a proven subset of the delegator's own effective allowed authority (intersected with the delegator's `Permissions Boundary` and company `denied_actions`).
- Non-Board actors can NEVER delegate company-denied actions, NEVER overwrite Board-owned policies, and NEVER grant `live` access they do not hold.
- Founding CEO policies separate `founding-ceo-policy` (granting `connector.list` and sandbox/test `connector.*`) from `founding-ceo-boundary` (`connector.*` ceiling) so CEO can delegate sandbox connectors autonomously while keeping `live` connectors strictly Board-gated.

---

## 3. Protected Paths & Board Approvals

- **Protected Repository Paths:** `.sourdough/protected_paths.json` plus mandatory built-in defaults (`CHARTER.md`, `.sourdough/checks.json`, `.sourdough/protected_paths.json`) require explicit Board merge authority (`company.publish` + `LocalGitRepoStore` `repo_write_lock`).
- **Config Mutations:** `PATCH /v1/admin/config` uses SHA-256 `base_hash` CAS + RFC 7396 Merge Patch with explicit `replace_paths` and is restricted strictly to `:8080` Board actors.

---

## Target Evolution (Proposed RFCs)

- **Two-Direction Managed Controls** (Top-Down Hard Controls vs. Bottom-Up clamped Operating Defaults), **Testable Policy Rules** verified by `pre-receive`, **6-Step Monotonic `require_approval` Lattice** (`deny > require_approval > allow > default_deny`) with `approval_requests` table, and **`StageConfigChanges`** Board approval cards: **[RFC 04](../engineering/rfcs/04-validation-governance-readiness-and-signals.md)**.
