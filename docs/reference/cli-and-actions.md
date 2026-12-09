# CLI, Built-In Actions & Error Reference

This page is the single authoritative inventory for both CLIs, all **35 built-in actions** (`31` static Core actions + `2` connector discovery/view actions + `2` Plane 1 Company App View read actions), and all **11 canonical error codes**.

---

## 1. Operator CLI (`sourdough`, `src/sourdough/cli.py`)

Communicates strictly with `:8080` `admin_ingress` (zero direct database imports):

| Command | Purpose |
|---|---|
| `sourdough health` | Query `GET /healthz` |
| `sourdough status` | Query `GET /v1/admin/status` |
| `sourdough init` | Bootstrap founding company via `POST /v1/admin/bootstrap` |
| `sourdough export` | Export portable secret-free company template via `POST /v1/admin/export` |
| `sourdough pause` | Engage `Operational Pause` scope |
| `sourdough resume` | Lift `Operational Pause` scope |
| `sourdough config get` | Fetch redacted `RuntimeConfig` and `base_hash` |
| `sourdough config patch` | Apply CAS `PATCH /v1/admin/config` |
| `sourdough call <action>` | Invoke any action via `POST /v1/admin/actions/call` |

## 2. Agent-Native Sandbox CLI (`sd`, `src/sourdough/sdk/cli.py`)

Stdlib-only Plane 2 CLI talking exclusively to `:8000 /v1/actions*`:

| Command | Purpose |
|---|---|
| `sd actions` | List authorized action names and summaries |
| `sd describe <action>` | Inspect exact JSON Schema and metadata for an action |
| `sd call <action> --json '<obj>'` | Execute an action (supports `--idempotency-key`, `--dry-run`, `--fields`) |
| `sd verify` | Run local `.sourdough/checks.json` commands inside the sandbox |

---

## 3. Built-In Action Catalog (35 Total)

| Domain | Action | Mutating | Handler Owner |
|---|---|---|---|
| **Company** | `company.status` | No | `company/handlers/company.py` |
| | `company.publish` | Yes | `company/handlers/company.py` |
| | `company.scorecard` | No | `company/handlers/company.py` |
| | `company.readiness` | No | `company/handlers/company.py` |
| **Work** | `work.list` | No | `company/handlers/work.py` |
| | `work.get` | No | `company/handlers/work.py` |
| | `work.create` | Yes | `company/handlers/work.py` |
| | `work.update` | Yes | `company/handlers/work.py` |
| | `work.comment` | Yes | `company/handlers/work.py` |
| | `work.record_outcome` | Yes | `company/handlers/work.py` |
| | `work.validate` | Yes | `company/handlers/work.py` |
| **Governance** | `agent.list` | No | `company/handlers/governance.py` |
| | `agent.hire` | Yes | `company/handlers/governance.py` |
| | `agent.update` | Yes | `company/handlers/governance.py` |
| | `policy.list` | No | `company/handlers/policies.py` |
| | `policy.upsert` | Yes | `company/handlers/policies.py` |
| | `policy.binding` | Yes | `company/handlers/policies.py` |
| **Approvals & Config** | `approval.list` | No | `company/handlers/approvals.py` |
| | `config.stage_patch` | Yes | `company/handlers/approvals.py` |
| **Scheduling** | `timer.list` | No | `company/handlers/scheduling.py` |
| | `timer.set` | Yes | `company/handlers/scheduling.py` |
| | `subscription.list` | No | `company/handlers/scheduling.py` |
| | `subscription.set` | Yes | `company/handlers/scheduling.py` |
| **Finance** | `ledger.accounts` | Yes *(list/create)* | `company/handlers/finance.py` |
| | `ledger.post` | Yes | `company/handlers/finance.py` |
| | `ledger.transactions` | No | `company/handlers/finance.py` |
| | `ledger.report` | No | `company/handlers/finance.py` |
| **Oversight** | `usage.report` | No | `company/handlers/oversight.py` |
| | `outbox.list` | No | `company/handlers/oversight.py` |
| | `audit.list` | No | `company/handlers/oversight.py` |
| **Artifacts** | `artifact.read` | No | `company/handlers/artifacts.py` |
| **Connectors** | `connector.list` | No | `company/connectors/catalog.py` |
| | `connector.view` | No | `company/connectors/catalog.py` |
| **App Views** | `view.list` | No | `company/connectors/catalog.py` |
| | `view.render` | No | `company/connectors/catalog.py` |

*(Registered external connectors dynamically expose additional `connector.<name>.<tool>` actions gated by `PolicyService` and `ConnectorService`.)*

---

## 4. Canonical Error Codes & 4-Way `retry_class` (`src/sourdough/foundation/errors.py`)

Every `SourdoughError` and `ActionClientError` (`sdk/client.py`) carries a 4-way `retry_class` (`same_call | change_first | never | unknown_outcome`) enforcing `retryable == (retry_class == "same_call")`, optional structured `recovery` suggestions, optional smallest-first bounded `details` (with `omitted_details` when packed), and top-level `meta.provenance` on external connector errors:

| `ErrorCode` | HTTP Status | Default `retry_class` | Meaning |
|---|---|---|---|
| `unauthorized` | `401` | `never` | Missing, invalid, or revoked `ShiftToken` / actor auth |
| `policy_denied` | `403` | `never` | Denied by company guardrail, explicit deny, boundary, or default-deny |
| `not_found` | `404` | `never` | Target entity, route, action, or file does not exist |
| `shift_fenced` | `409` | `never` | Stale `fencing_token` from an expired or superseded shift |
| `version_conflict` | `409` | `change_first` | Optimistic concurrency (`expected_version` or `base_hash`) mismatch — re-read and update version |
| `precondition_failed` | `409` | `change_first` | Domain invariant or idempotency conflict (`idempotency_key_conflict`, `SchemaDriftError`, SoD not satisfied) |
| `validation_error` | `422` | `change_first` | Input schema or field validation failure (emits concise 1-sentence Teaching Refusals never echoing caller values) |
| `thrashing_detected` | `429` | `change_first` | Intra-shift Tool-Repeat Guard tripped (`>= 3` consecutive identical calls) |
| `rate_limited` | `429` | `same_call` | Upstream rate limit or daily budget ceiling reached (`retryable=True`) |
| `outcome_unknown` | `502` / `504` | `unknown_outcome` | External dispatch ended with ambiguous commit status (`ExternalTransportError`); reconcile before retrying |
| `paused` | `503` | `never` | Blocked by active `Operational Pause` scope (`CircuitBreakerOpenError` uses `503` with `retry_class="same_call"`) |
