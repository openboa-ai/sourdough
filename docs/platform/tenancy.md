# Multi-Company Tenancy & Isolation

Every `Company` in Sourdough is a strictly isolated sovereign tenant. Local open-source deployments, Self-Hosted deployments, and the Hosted Cloud Service run the **exact same tenancy model**: one OIDC-authenticated `User` account can belong to multiple `Companies`, operate inside one active `Company` at a time, and move a `Company` cleanly between local and hosted environments via portable Git `Workspace` + declarative company bundles without changing domain contracts.

---

## 1. Account-to-Company Hierarchy & Switch-Only View

```text
User (/account — Standard OIDC / OAuth 2.0 PKCE & RFC 8628; --dev-auth strictly offline contributor/CI tests)
 └── Member (company_id, user_id, role: owner | operator | viewer)
      ├── Company A (/<slug-a>/*)  [Isolated PostgreSQL Scope · Git Workspace · Blobs · Sandbox · Secrets · EventBus]
      └── Company B (/<slug-b>/*)  [100% Isolated Tenant]
```

- **Single-Active-Company Switch Invariant:** Humans manage profile, browser login sessions, and personal API keys at `/account`, while every company workspace route operates strictly inside **one active `Company` at a time** (`/<company-slug>/*`)—never showing multiple companies side-by-side. This eliminates fragmented attention and prevents resolving a `Proposal` in the wrong company.
- **Synchronous Teardown on Switch:** Switching companies synchronously closes the prior company's SSE stream, clears prior company client caches, and re-binds all subsequent API calls strictly to the newly selected `company_id`.
- **Race-Free Mandatory Owner Invariant:** Every non-deleted `Company` MUST retain at least one `Member` with `role = 'owner'`. Before removing or demoting any `owner`, the transaction locks the parent `companies` row `FOR UPDATE` first (strict top-down lock order, preventing concurrent demotion deadlocks), counts remaining owners, and fails closed (`409 Conflict`) unless `owner_count >= 2`—guaranteeing clear human accountability for every active `Company` and its `Agents`.

---

## 2. Structural Isolation Across Five Boundaries

Isolation is enforced structurally at every storage and execution boundary—never relying on application `WHERE` clauses or model prompts alone:

| Boundary | Hard Isolation Mechanism | Failure Mode Prevented |
|---|---|---|
| **1. Operational State (PostgreSQL 16+)** | Every company-scoped table plus `companies` enforces `ENABLE` + `FORCE ROW LEVEL SECURITY` strictly on `app.company_id` (zero `app.user_id` fallback on `members`), non-superuser runtime role (`BYPASSRLS = false`), transaction-scoped `SET LOCAL`, explicit `company_id = $1` query predicates + disabled edge SQL query caching, same-transaction membership verification (`FOR SHARE`), and composite `(company_id, id)` foreign keys ([`storage.md`](storage.md)). Personal credential & auth audit tables (`user_sessions`, `api_keys`, `auth_audit_log`) enforce `FORCE RLS` strictly on `app.user_id`. | Missing `WHERE company_id = ...`, cross-company `members` privilege escalation, edge pooler query-cache leakage, pooled connection variable bleed, demotion TOCTOU, and cross-company foreign key joins. |
| **2. Files (`GitProvider`)** | One dedicated Git `Workspace` repository per `Company`; zero shared repositories between companies ([`workspace.md`](workspace.md)). | Cross-company file reads, branch collisions, or history leaks. |
| **3. Artifacts (`BlobStore`)** | Every object key is strictly scoped under `companies/<company_id>/...` and verified against the authenticated request's `company_id` before read or write. | Cross-company dataset, screenshot, or tool-output exfiltration. |
| **4. Compute (`SandboxProvider`)** | Lazy, ephemeral, zero-secret `Sandbox` mounted strictly to one `Company`'s isolated `Task` branch (plus explicitly authorized read-only `/blobs/<id>` inputs); destroyed on session pause, cancel, or completion ([`agent-runtime/sandbox.md`](../agent-runtime/sandbox.md)). | Residual disk/process/memory leaks across companies or sessions. |
| **5. Secrets & Events (`SecretStore`, `EventBus`)** | `Secrets` are encrypted and indexed strictly under `(company_id, secret_id)`; `EventBus` channels isolate pub/sub strictly to `company:<company_id>`. | Cross-company credential access or SSE event leakage. |

---

## 3. Company Lifecycle (`active` · `Company Pause` · `deleted`)

| State / Flag | Behavior | Transition Rules |
|---|---|---|
| **`active`** (`paused = false`) | Normal autonomous operation: `Triggers` fire, `Sessions` execute, `Gateway` dispatches allowed actions. | Created atomically via narrow `SECURITY DEFINER` `create_company` by an authenticated `User` (who becomes initial `owner`), initializing the company record, default `Policy` & `Budget`, and starter Git `Workspace`. |
| **`Company Pause`** (`paused = true`) | **Instant (`0ms`) human emergency kill switch:** active `Sessions` abort their worker loops immediately, destroy attached `Sandboxes`, release leases, and park cleanly (`running -> queued` at `$0` idle, skipped by schedulers while paused); autonomous `Gateway` calls fail closed and `Triggers` stop firing. Lease-independent settlement still records in-flight receipts and partial spend; all durable data stays intact so work resumes cleanly via `start == recover`. *(Operating budget exhaustion uses `$0`-idle `not_before_at` deferral rather than flipping manual `Company Pause`.)* | May be activated by any `owner` or `operator`; may be resumed **only** by an `owner`. |
| **`deleted`** | Terminal state. Fails closed (`409 active_external_actions_unresolved`) if any `external_actions` row has `status IN ('executing', 'unknown')`, preserving financial and audit evidence until settled/reconciled. Otherwise executes one synchronous DB transaction flipping `paused = true` and `status = 'deleted'`, revoking all members' company-scoped `api_keys` (`revoked_at = now()`) synchronously via narrow `SECURITY DEFINER` `revoke_company_api_keys(company_id)` (verifying `companies.status = 'deleted'` fail-closed under `FORCE RLS`), cancelling active `Triggers`, `Sessions` (`lease_epoch + 1`), pending `Proposals`, pending merge fulfillments (`fulfillment_status = 'cancelled'`, `fulfillment_lease_epoch + 1`), and un-dispatched `External Actions` (`held -> cancelled`), and returning `202 Accepted`. An idempotent background purge then destroys active `Sandboxes`, purges `Secrets`, `BlobStore` artifacts, and Git `Workspace`, and calls `purge_deleted_company(company_id)` (`SECURITY DEFINER`, verifying `status = 'deleted'` fail-closed, cascading company-scoped `api_keys`). | Executable **only** by an `owner` with interactive auth (browser cookie or fresh OIDC step-up `id_token` — never a raw `sd_usr_` key alone) and explicit slug confirmation (`X-Confirm-Company-Slug` header); irreversible and idempotent across retries. |

---

## 4. Open-Core Portability & External Quota Seam

- **Zero Billing or SaaS Quotas in Core:** Open-source Core imposes zero artificial limits on company count, member count, or agent count.
- **Hosted Cloud Enforcement Outside Core:** The separate private Hosted Sourdough Service enforces subscription plans, company caps, and fair-share rate limits strictly at outer HTTP middleware and the hosted `LlmGateway` / `SandboxProvider` adapters—keeping Core 100% uncrippled and identical across local and cloud deployments.
