# RFC 06: Orthogonal Connector Operating Boundaries

- **Status:** Proposed
- **Target Schema Impact:** **0 new Core tables** (22 Core tables preserved). Alembic `0012_connector_operating_boundaries` alters `connectors` to add `ledger_authority` and `target_binding_json` and drop `environment`.
- **Owning Wiki Pages (on merge):** [External Connectors](../../extend/connectors.md), [Company Readiness](../../capabilities/company-readiness.md), [Governance & Policy](../../security/governance-and-policy.md), [Trust & Isolation](../../security/trust-and-isolation.md), [Control Plane API](../../reference/control-plane-api.md), [Schema & Config](../../reference/schema-and-config.md), [D-04](../decisions/D-04-dynamic-iam-and-pause.md), [D-07](../decisions/D-07-zero-secret-connectors.md), [D-14](../decisions/D-14-readiness-effectiveness-rsi.md).

---

## 1. Purpose & Problem Statement

Modeling external service boundaries with a single tri-state `connectors.environment` (`sandbox | test | live`) and a single global toggle `company.allow_live_connectors: bool` conflates four orthogonal operating concerns:

1. **False Environment Labels on Real Endpoints:** External services such as GitHub (`https://api.github.com`, `https://api.githubcopilot.com/mcp/`) do not have a separate "sandbox" endpoint. Labeling a production endpoint as `environment="sandbox"` silently bypasses `company.allow_live_connectors=false` and the Readiness `L5` gate while still mutating real external repositories.
2. **All-or-Nothing Action Risk:** A single boolean `allow_live_connectors` cannot distinguish safe read-only queries (`read`), reversible internal collaboration (`internal_write`, such as opening a draft pull request or posting an internal note), irreversible external commitments (`external_commit`, such as merging to `main`, deleting a repository, or publishing externally), and monetary movements (`financial_commit`).
3. **Conflated Ledger Eligibility:** Corporate General Ledger posting eligibility currently checks `connector.environment == "live"`, coupling engineering and collaboration connectors to accounting isolation instead of declaring ledger authority explicitly.
4. **Misaligned `L5` Promotion Gate & Client Parity Bug:** Readiness `L5` currently gates a connector label (`environment="live"`) rather than irreversible autonomous privileges, and `apps/client/src/connectors/connectorAccess.ts` evaluates `s.effect === "allow"` while omitting `"require_approval"`, under-reporting approval-gated employee access in the Board Client.

---

## 2. Target Architectural Contracts

### 2.1 Four Orthogonal Operating Boundaries

| Legacy Concept (Removed) | Authoritative Replacement | Owner & Default |
|---|---|---|
| `connectors.environment` (`sandbox \| test \| live`) | **1. `target_binding`** (`connectors.target_binding_json`) | `ConnectorRecord`: `{account_label, aud_tenant?, installation_id?, resource_scopes[], allowed_auth_hosts[]}` binding a connector to an explicit external account, organization, workspace, or repository scope. Separate staging vs. production instances bind distinct targets (e.g. `github-lab` vs. `github-prod`) rather than fake environment labels. |
| `company.allow_live_connectors: bool` | **2. OS-Owned Per-Action `effect_class` + `company.external_effect_policy`** | `call_policy.action_policies.<action>.effect_class` (`read \| internal_write \| external_commit \| financial_commit`; unclassified mutating actions fail closed to `external_commit`; verified read-only actions map to `read`) intersected with Top-Down Hard Control `company.external_effect_policy` (default: `read="allow"`, `internal_write="allow"`, `external_commit="require_approval"`, `financial_commit="deny"`). |
| `connector.environment != "live"` (finance guard) | **3. Explicit `ledger_authority`** (`connectors.ledger_authority`) | `ConnectorRecord`: `none \| simulated \| authoritative` (default `none`). Non-financial connectors use `none`; paper/test payment or settlement providers use `simulated` (`financial.settled` rewritten to `simulated_settlement`); only `authoritative` connectors may emit authoritative `financial.settled` events eligible for Corporate General Ledger posting. |
| `L5` gate on `environment == "live"` | **4. Readiness `L5` Irreversible-Privilege Gate** | `ReadinessService` gates two irreversible promotions below `L5`: (a) registering/promoting a connector to `ledger_authority="authoritative"`, and (b) weakening `company.external_effect_policy.{external_commit, financial_commit}` to `"allow"` (unattended autonomous execution without per-call approval). Both remain overridable only by an authorized Board principal with `override_readiness_gate=true` and `override_reason` (`>= 5` chars), recorded atomically in `audit_log` and `operational_signals`. |

### 2.2 Schema & Migration (`0012_connector_operating_boundaries`)

- Core table count remains **22 tables** (`CORE_METADATA`).
- `connectors` table updates (`schema.py` + `ConnectorRecord` in `foundation/contracts/state_models.py`):
  - Add `ledger_authority TEXT NOT NULL DEFAULT 'none'` with `CHECK(ledger_authority IN ('none', 'simulated', 'authoritative'))`.
  - Add `target_binding_json TEXT NOT NULL DEFAULT '{}'` storing canonical JSON validated by `ConnectorTargetBinding` (`account_label`, `aud_tenant`, `installation_id`, `resource_scopes`, `allowed_auth_hosts`).
  - Remove `environment` column and `ck_connectors_env` constraint cleanly via dialect-safe migration (SQLite `batch_alter_table` with `PRAGMA foreign_keys` preservation and `PRAGMA foreign_key_check`; native DDL on PostgreSQL).
  - Deterministic upgrade backfill from existing rows: `environment = 'live'` maps to `ledger_authority = 'authoritative'` when the connector carries financial settlement topics or config markers, otherwise `ledger_authority = 'none'` (preserving safe non-ledger default for general SaaS connectors); `environment = 'test'` maps to `'simulated'` when financial topics exist else `'none'`; `environment = 'sandbox'` maps to `'none'`. Downgrade restores `environment` deterministically.

### 2.3 Action Classification, Policy Lattice & Hard Controls

- **`ConnectorCallPolicyConfig` (`company/connectors/http_client.py`):**
  - Extend `ActionPolicyOverride` with `effect_class: Literal["read", "internal_write", "external_commit", "financial_commit"] | None = None`.
  - Add pure resolver `resolve_effective_effect_class(spec, *, requires_explicit_read_only, call_policy) -> ConnectorEffectClass`:
    1. Explicit `override.effect_class` takes precedence. If `override.effect_class == "read"` and `override.outbox_required is True`, reject at config validation (`422`) so illegal states are unrepresentable.
    2. Otherwise, if `resolve_effective_read_only(...)` is `True`, return `"read"`.
    3. Otherwise fail closed to `"external_commit"`.
- **Company Hard Control (`foundation/config.py`, `foundation/managed_controls.py`):**
  - Replace `CompanyConfig.allow_live_connectors` with `CompanyConfig.external_effect_policy: ExternalEffectPolicyConfig`:
    - `read: Literal["allow", "require_approval", "deny"] = "allow"`
    - `internal_write: Literal["allow", "require_approval", "deny"] = "allow"`
    - `external_commit: Literal["allow", "require_approval", "deny"] = "require_approval"`
    - `financial_commit: Literal["allow", "require_approval", "deny"] = "deny"`
  - `managed_controls.py` classifies `external_effect_policy`, `company.external_effect_policy`, and each `company.external_effect_policy.<class>` key as Top-Down Hard Controls with strict monotonic rank `deny (0) < require_approval (1) < allow (2)`. Git pushes to `.sourdough/policies/*.json` fail closed if they weaken any class (increase rank) or drop an existing restriction.
- **6-Step Monotonic IAM Lattice (`company/governance/policy.py`, `policy_service.py`):**
  - Connector action context carries `effect_class` and `ledger_authority` (resolved exclusively on Plane 1 from OS-owned records) instead of `env`.
  - Step 2 evaluates `company.external_effect_policy[effect_class]` for `connector.<name>.<action>` and `connector.view` (which has `effect_class="read"`):
    - `"deny"` -> immediate **DENY** (`company_guardrail_effect_denied`).
    - `"require_approval"` -> NEVER elevates a zero-grant actor; after explicit `deny`, `boundary`, and `grant` checks succeed, forces `approval_required` unless `approval_granted=True`.
    - `"allow"` -> normal `deny > require_approval > allow > default_deny` evaluation.
  - `can_action_possibly_be_allowed()` hides actions whose `effect_class` is `"deny"` under `company.external_effect_policy`, while keeping `"require_approval"` actions discoverable for employees holding grants.
- **Inbound Event & Ledger Isolation (`company/connectors/ingress.py`):**
  - Replace `rec.environment != "live"` rewrite with explicit `rec.ledger_authority` handling:
    - `ledger_authority == "simulated"` rewrites `financial.settled` -> `simulated_settlement`.
    - `ledger_authority == "none"` rewrites `financial.settled` -> `non_ledger_settlement`.
    - `ledger_authority == "authoritative"` preserves `financial.settled`.
  - Inbound event payloads stamp `ledger_authority` and `target_account` (scrubbed `account_label`) rather than `environment`.
- **Readiness Engine (`company/intelligence/readiness.py`, `readiness_checks.py`):**
  - L2 `connector_egress_safe` and L5 `connector_rate_and_circuit_limits` reject `allow_http` or `allow_private_ips` on any active connector with `ledger_authority == "authoritative"` or any pinned/configured mutating action.
  - L5 `charter_authority` check `external_effect_policy_bounded` verifies explicit `external_effect_policy` governance and valid `target_binding` on active connectors.
  - `ReadinessService` enforces the `L5` gate on both:
    - `enforce_authoritative_connector_gate(...)` when registering/patching a connector into `ledger_authority="authoritative"`, and
    - `enforce_autonomous_effect_policy_gate(...)` when `PATCH /v1/admin/config` elevates `external_effect_policy.external_commit` or `financial_commit` to `"allow"` (both supporting Board `override_readiness_gate=true` + `override_reason`).

### 2.4 Preset Manifests, Admin API & Board Client

- **Manifests (`external/connectors/*/manifest.json`):** Replace `default_environment` with `default_ledger_authority` (`"none"` for `github`, `mcp`, `http_webhook`) and `default_target_binding` (`account_label`, `resource_scopes`, `allowed_auth_hosts`), plus explicit `default_call_policy.action_policies` defaults where known.
- **Typed FastAPI OpenAPI Contract (`:8080`):** Update connector request/response DTOs, config patch readiness-override fields, and regenerate `apps/client/src/api/openapi.json` and `apps/client/src/api/schema.d.ts`.
- **Board Client (`apps/client/src/connectors/connectorAccess.ts` & pages):**
  - Fix `connectorAccess.ts` to treat `"require_approval"` as a grant-like statement (matching server `policy.py`), reporting `"requires_approval"` and `"blocked_effect_policy"` statuses accurately.
  - Replace `environment` badges and `allow_live_connectors` toggles in Connect, Settings, Connector Access, and Readiness views with `target_binding`, `ledger_authority`, and `external_effect_policy` controls.

---

## 3. Acceptance Oracles

1. **Zero Fake Environment Labels:** `github` preset registers cleanly with `ledger_authority="none"` and explicit `target_binding` (`account_label`, `resource_scopes`) on real GitHub endpoints without requiring `L5` or fake `"sandbox"` labels.
2. **Per-Action `effect_class` Enforcement:** Under default `company.external_effect_policy`, an employee granted `connector.github.*` executes `read` and `internal_write` actions directly, triggers a single-use `approval_requests` receipt on unclassified mutating / `external_commit` actions, and is denied (`company_guardrail_effect_denied`) on `financial_commit` actions. An actor with zero grant receives `default_deny` and cannot create an approval request.
3. **Explicit `ledger_authority` Isolation:** Inbound `financial.settled` from `ledger_authority="none"` rewrites to `non_ledger_settlement`; `ledger_authority="simulated"` rewrites to `simulated_settlement`; only `ledger_authority="authoritative"` emits `financial.settled`.
4. **Dual `L5` Gate Enforcement:** Below Readiness `L5`, promoting a connector to `ledger_authority="authoritative"` OR patching `company.external_effect_policy.external_commit="allow"` fails closed with `409 precondition_failed`; explicit Board override with `override_readiness_gate=true` and `override_reason` succeeds and atomically records `audit_log` and `operational_signals`.
5. **Migration, Hard Controls & Client Parity:** Alembic `0012` upgrades and downgrades cleanly with `PRAGMA foreign_key_check`; `.sourdough/policies/*.json` rejects weakening `external_effect_policy` on push; `connectorAccess.ts` unit tests verify `"require_approval"` statements, `"blocked_effect_policy"`, and regenerated OpenAPI client types pass `tsc --noEmit` and `vitest run`.
