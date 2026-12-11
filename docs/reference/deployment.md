# Deployment Profiles, Repository Boundaries & Portability

**Local, Self-Hosted, and Hosted Cloud are one product—not separate products.** Open-source Core (`openboa-ai/sourdough`) contains **zero cloud-vendor SDKs, zero billing tables, and zero paywalled security controls**. Every deployment runs the exact same Core engine, standardizes on PostgreSQL 16+ `FORCE RLS` (`platform/db`), requires standard OIDC authentication (`OIDC_ISSUER_URL` via `Authlib` PKCE & RFC 8628), packages as **one multi-role `sourdough-server` artifact (`--role all | api | worker | coordinator`)**, and swaps volatile infrastructure strictly behind the **Six Swappable Infrastructure Ports** ([`architecture/system.md`](../architecture/system.md#4-open-core-boundary--six-swappable-infrastructure-ports)).

This guarantees a **local-first PoC path**: founders start running a real autonomous company locally on day one (`sourdough dev`) and transition that exact company seamlessly to 24/7 self-hosted or managed cloud infrastructure later with zero Core rewrites.

---

## 1. Long-Term Repository & Documentation Separation (Zero Forking, Zero Drift)

To keep open-source Core, commercial 24/7 cloud hosting, and vertical company workloads cleanly decoupled over years:

| Repository Layer | Visibility | Strict Ownership (Code & Documentation) | Strictly Excluded |
|---|---|---|---|
| **1. `openboa-ai/sourdough` (Core — This Repo)** | Public OSS | Core engine (`foundation/`..`api/`), PostgreSQL 16+ migrations, `sourdough` CLI, Web UI (`apps/client/`), local & self-hosted 6-Port adapters, single multi-role `sourdough-server` image, importable **`sourdough-contracts`** adapter test suite, evergreen architecture specs (`docs/`), and the vendor-neutral External Host Integration Contract (§2.3). | Cloud-vendor SDKs/IaC, billing/credits/subscriptions, commercial host incident runbooks, single-industry vertical schemas. |
| **2. Managed / Hosted Cloud Repo** *(Separate Private Repo)* | Private | Pins Core strictly by immutable SemVer release (`sourdough-core==vX.Y.Z` / image `@sha256:`)—**never forks Core**. Owns outer edge (TLS, WAF, billing, plans, credit/quota middleware), concrete cloud-vendor 6-Port adapters (supporting both managed LLM credits and customer BYOK `Secrets`), managed OIDC config, IaC, and hosted-only architecture/billing/incident docs. | Copying or patching Core domain logic locally (all engine changes land in Core first and flow downstream via SemVer bump PR). |
| **3. Company Workspaces** *(Per-Company Git Repos)* | Private *(User-Owned)* | Standard Git `Workspace` (`COMPANY.md`, `.sourdough/**`, `memory/**`, `agents/*/memory.md`, `skills/**`, deliverables, domain `sandbox_image` builds, and domain `Connectors`). | Any coupling back into Core schemas, APIs, or navigation. |

---

## 2. Three Deployment Profiles & External Host Integration Contract

### 2.1 Profile 1 — Local-First PoC (`sourdough dev`)
Single-command local deployment with full production-grade schema, RLS, and tenancy parity (`--role all` default):
- **Bootstrap, Migrations & Sleep-Safe `cron` Recovery:** `sourdough dev` connects to local PostgreSQL 16+ (honoring explicit `DATABASE_URL`, a local Postgres 16+ container, or embedded native `pg0-embedded` under `~/.sourdough/pgdata`), runs `sourdough migrate`, advances any past-due `cron` triggers unconditionally to `next_occurrence_strictly_after(now())` on startup/laptop-sleep wake (zero backlog storms; one-shot `timer` triggers fire once cleanly), and binds Server + Web UI to `http://127.0.0.1:4310` (`--port`) with strict loopback `Host` header allowlisting.
- **Mandatory OIDC Auth & Offline Sessions:** Standard public-client OIDC PKCE (browser, loopback callback `http://127.0.0.1:<port>/api/v1/auth/callback`) + RFC 8628 Device Flow (`sourdough login`) via `Authlib`. Official builds default `OIDC_ISSUER_URL` to a unified OIDC issuer so local and hosted deployments share one account; custom self-host builds configure their own `OIDC_ISSUER_URL` and `OIDC_CLIENT_ID`. Discovery/JWKS fetches lazily on `/auth/login` so existing local `user_sessions` keep working offline (`--dev-auth` is strictly an offline contributor/CI test flag).
- **Local Six-Port Bindings:**
  - **`GitProvider`:** Local bare/ODB Git repository (`Dulwich`) under `~/.sourdough/workspaces/<company_id>/`.
  - **`BlobStore`:** Local content-addressed directory under `~/.sourdough/blobs/` (`artifacts/` + 30d-TTL `ephemeral/`).
  - **`EventBus`:** Ephemeral in-process broadcast channel.
  - **`SandboxProvider`:** Hardened local Docker OCI container (`--network=none`; fails closed on `sandbox_exec` if unavailable).
  - **`SecretStore`:** Local OS keyring (`keyring`) or AES-256-GCM vault (`cryptography`, `SOURDOUGH_VAULT_KEY_FILE`, mode `0600`).
  - **`LlmGateway`:** Direct official async provider SDKs (`anthropic-native`, `openai-native`, `google-native`, `openai-compat`) via company BYOK `Secrets` or user-configured OpenAI-compatible endpoints.
  - *Isolated Browser (Optional Standard MCP `Connector`):* Official `@playwright/mcp` in an isolated zero-workspace, zero-secret container with L3/L4 non-public-IP egress blocking and per-session browser context teardown.

### 2.2 Profile 2 — Self-Hosted Production (Single-Node or Multi-Replica)
Runs the unmodified multi-role `sourdough-server` image on user-owned infrastructure:
- **PostgreSQL 16+ Role Separation & Pooling:** Provision two distinct DB roles: a **migrator role** used solely by `sourdough migrate` for DDL, and a **non-superuser, non-DDL runtime role (`BYPASSRLS = false`)** used by `sourdough-server` behind transaction-mode pooling with edge SQL query caching disabled.
- **Stateless Replicas & Shared Cookie Key:** Run `--role all` on a single node, or split `--role api`, `--role worker`, and `--role coordinator` across replicas sharing `AUTH_COOKIE_AEAD_KEY` (+ optional `AUTH_COOKIE_AEAD_PREVIOUS_KEY` for zero-downtime key rotation), standard `OIDC_ISSUER_URL` + `OIDC_CLIENT_ID` (Enterprise SAML/SCIM federates via any OIDC broker), and scrubbed `OTLP` telemetry.
- **Self-Hosted Six-Port Bindings:**
  - **`GitProvider`:** Single-node self-host mounts a persistent bare Git volume (`Dulwich`) with zero separate Git service; **multi-replica deployments serialize writes per `company_id`** via a thin object-store-backed Git adapter/sidecar (or dedicated Git ODB/RPC worker)—never uncoordinated concurrent local disk writes across replicas and never requiring a heavyweight distributed Git cluster.
  - **`BlobStore`:** S3-compatible object store (or single-node persistent volume).
  - **`EventBus`:** Dedicated session-mode PostgreSQL `LISTEN/NOTIFY` connection for multi-replica SSE fan-out.
  - **`SandboxProvider`:** Control-plane-isolated air-gapped **MicroVM or user-space-kernel** worker (`network = off`; shared-kernel standard containers fail closed at startup in `ENV=production` / multi-tenant mode). **NEVER mount `/var/run/docker.sock` inside the secret-holding `sourdough-server` container** (`PRINCIPLES.md` #4).
  - **`SecretStore`:** Local AEAD vault (single-node) or pluggable KMS/vault adapter implementing `SecretStore`.
  - **`LlmGateway`:** Identical official async provider SDKs via company BYOK `Secrets` or user-configured endpoints.

### 2.3 Profile 3 — Vendor-Neutral External Host Integration Contract (Managed Cloud Interface)
Any managed multi-tenant host (including a separate private Hosted Cloud repository) attaches unmodified Core strictly at the Composition Root and outer HTTP boundary—Core imports **zero** cloud-vendor SDKs and holds **zero** hosted-specific architecture diagrams or billing code. Conformance requires four contracts:

1. **Six Swappable Ports Verified by `sourdough-contracts`:** Every concrete cloud adapter (`GitProvider` [per-company serialized object-store-backed Git], `BlobStore`, `EventBus`, `SandboxProvider` [MicroVM / user-space-kernel, `@sha256:` pinned, `network = off`, `$0` idle], `SecretStore` [KMS envelope], `LlmGateway` [supporting managed credits and/or customer BYOK `Secrets`]) MUST pass Core's importable `sourdough-contracts` test suite in host CI on every Core version bump.
2. **Complete 7-Item Wakeup Coordinator + Mandatory PostgreSQL Fallback Sweep:** Any external alarm/scheduler coordinator MUST track all seven wake and maintenance duties—backed by a bounded periodic PostgreSQL `SECURITY DEFINER` fallback sweep so a replica crash between DB commit and alarm registration always converges (`start == recover`):
   1. Due `triggers.next_fire_at`,
   2. Due `sessions.wait_expires_at` (`session_wait` timeouts),
   3. Due `sessions.not_before_at` (operating budget and P3 learning deferrals),
   4. Expired pending `proposals.expires_at`,
   5. Expired `sessions.lease_expires_at` and pending gated-merge `proposals.fulfillment_status = 'pending'` (`fulfillment_lease_expires_at`),
   6. Deterministic `$0`-LLM OS anomaly sensors and pause-exempt edge-triggered outbound `Waiting on you` `channel` escalations (plus optional founder-opted `'periodic_briefing'` dispatches), and
   7. Pause-exempt hygiene sweepers (orphan `sandbox_id` with `60s` creation-age grace, revoked/superseded `secrets`, expired `idempotency_keys`, expired `user_sessions` and aged `triggers(status = 'fired')`, stale `task/<task_id>` Git branches for terminal `done | cancelled` tasks, `BlobStore` `ephemeral/` objects past their 30-day TTL, and `companies.status = 'deleted'` purge).
3. **Fleet Thundering-Herd & Noisy-Neighbor Protection:**
   - Apply **deterministic per-company jitter (`0..300s` hashed from `company_id`)** on `00:00 UTC` budget/learning `not_before_at` deferrals so hundreds of companies never detonate simultaneously at midnight.
   - Enforce **`RuntimeConfig.max_worker_concurrent_sessions`** globally per worker replica paired with fair round-robin claiming across `company_id` so one tenant's burst never starves neighboring tenants.
4. **Zero-Downtime Rolling Deploy & Zero-Content Ops Observability:**
   - Run `sourdough migrate` under the migrator DB role **before** shifting traffic; every Core migration follows strictly backward-compatible Expand -> Migrate -> Switch -> Contract rules so `N-1` server replicas stay live during deploys and image rollbacks never require destructive DB downgrades.
   - Emit strictly **Zero-Content `OTLP` telemetry** (structured IDs `company_id`/`task_id`/`session_id`/`trace_id`, latencies, error codes, and SLO signals: queue wait lag, lease-expiry rate, sandbox boot p95, merge-conflict rate, outbound alert failure rate, orphan-reap count—**zero tenant prompts, `COMPANY.md`, `Memory`, or `Secrets`**). `/healthz` reports process liveness; `/readyz` fails closed on PostgreSQL, `GitProvider`, `BlobStore`, and schema-version compatibility everywhere (and additionally fails closed on `SandboxProvider` strictly for `--role worker` in `ENV=production`, reporting sandbox status as a non-blocking readiness diagnostic locally so non-compute work continues per [`agent-runtime/sandbox.md`](../agent-runtime/sandbox.md#1-lazy-lifecycle-digest-pinned-images--per-session-isolation-0-idle)).

---

## 3. Seamless Local <-> Cloud Portability (`export`, `import` & Guided `move`)

A `Company` founded locally in `sourdough dev` moves losslessly to Self-Hosted or Hosted Cloud (and back) without proprietary file formats or split-brain double execution:

1. **Export (`GET /api/v1/companies/{company_id}/export`, `owner`, permitted while paused):**
   - Produces one vendor-neutral versioned bundle containing:
     - **Standard Git `Workspace` Archive:** Full `main` repository history (`COMPANY.md`, `.sourdough/**`, `memory/**`, `agents/*/memory.md`, `skills/**`, and project deliverables).
     - **Durable `BlobStore` Artifacts & `artifacts_manifest.json`:** All durable non-ephemeral `BlobStore` artifact objects (`artifacts/<blob_id>`, excluding 30-day `ephemeral/` tool-spill objects) plus `artifacts_manifest.json` recording `{ blob_id, content_sha256, content_type, bytes }` so datasets and deliverables referenced from `memory/**`, project files, or `artifact_refs` move losslessly with zero dangling blob pointers.
     - **Versioned Declarative `company.json` (`bundle_schema_version: 1`):** Company `name`, portable `policy_json` (replacing source `default_agent_id` with portable `default_agent_slug` so zero raw source UUIDs leak across companies), `agents` definitions (immutable `slug`, `role_summary`, `model_preference`, `sandbox_image`, narrowed `policy_json`), `connectors` definitions (`slug`, `kind`, `config_json`), `triggers` definitions (`owner_agent_slug`, optional `connector_slug`, `kind`, `priority_lane`, `spec_json`, `pace_limits_json`), and **`taste_precedents`** (scrubbed, user-anonymized `proposals` where `status IN ('approved', 'steered', 'rejected')` carrying non-empty `resolution_note` or governance rulings so permanent founder taste calibration survives local-to-cloud moves).
     - **Zero Secrets & Zero Raw SQL Run Traces:** Plaintext `Secrets` and `store_ref` handles are never exported; raw historical SQL execution traces (`session_events`, `audit_log`, live `proposals` foreign-key rows, `users`) and transient `ephemeral/` tool spills stay local to their originating environment.
2. **Hardened Import (`POST /api/v1/companies/import`, Authenticated `User`):**
   - Enforces hard operator bounds (`RuntimeConfig.max_import_bundle_bytes` [default `256 MiB`, `413` on overflow], `max_import_git_objects` [default `100_000`], strict `bundle_schema_version` validation, SHA-256 verification of every `artifacts_manifest.json` blob, rejecting symlinks, submodules, and Hard-Denied paths before writing, with atomic cleanup on failure).
   - Allocates a **fresh target `company_id`** and non-colliding `slug`, binding strictly the importing `User` as initial `owner` (never upserting arbitrary foreign `users` rows).
   - Initializes an empty target Git repo (`init_company_repo(company_id, empty=true)`), imports the Git archive via `GitProvider.import_archive`, uploads each verified artifact from `artifacts_manifest.json` into target `BlobStore` under `<target_company_id>/artifacts/<blob_id>` (preserving globally unique `blob_<uuidv7>` IDs so every copied workspace reference resolves intact!), commits one founder-attributed `memory/imported-taste-precedents.md` file when `taste_precedents` is non-empty, and creates declarative `agents` and `connectors` first, then resolves `owner_agent_slug`, `connector_slug`, and `policy_json.default_agent_slug` deterministically to the newly allocated target `agent_id` / `connector_id` UUIDs (failing closed `422` on any dangling slug) to insert `triggers` and final `policy_json` atomically in **`paused = true`** state.
3. **Split-Brain-Safe Guided Move (`sourdough company move --to <target-url>` / Web `"Move to Cloud"`):**
   - Built strictly on top of `/pause`, `/export`, `/import`, `/secrets`, and `/resume` (zero extra server state):
     1. **Pause the source `Company` first (`POST /pause`)** to fence all new autonomous dispatches and prevent split-brain double execution across local and cloud; **then** wait for any in-flight `executing` `External Actions` to settle lease-independently and verify **zero** `executing | unknown` actions remain (blocking until reconciled so no unsettled source mutation escapes before export).
     2. Streams source `/export` directly into target `/import` (zero manual archive download/upload).
     3. Renders the exact checklist of missing `Secrets` (omitting LLM BYOK if the target host supplies managed LLM credits) and any external `channel` inbound webhook URLs to repoint.
     4. Resumes the target (`POST /resume` with `owner` interactive auth) while leaving the source safely `paused` as an intact local backup.

---

## 4. Configuration & Startup Fail-Closed Discipline (`RuntimeConfig`)

Configuration parses once at the Composition Root into an immutable typed `RuntimeConfig` rejecting unknown or contradictory fields fail-closed:
- Fails closed if `--dev-auth`, plain-HTTP loopback `Connectors`, or `cookie_secure = false` is enabled on any non-loopback bind address (`!= 127.0.0.1 / ::1`) or in `ENV=production` (non-loopback/production requires HTTPS + `__Host-` + `Secure` cookies and `AUTH_COOKIE_AEAD_KEY`), OR if a multi-tenant / `ENV=production` deployment attempts to run shared-kernel standard containers instead of MicroVM or user-space-kernel isolation, OR uses mutable non-digest OCI image tags.
- **Canonical `RuntimeConfig` Safety Defaults (Single Authoritative List — Never Tenant-Editable in `companies.policy_json`):**
  - *Compute & Worker Fleet:* `sandbox_compute_second_micros` (`0` locally; deployment rate card when metered), `max_worker_concurrent_sessions` (`16`), `graceful_drain_seconds` (`30`), `midnight_deferral_jitter_max_seconds` (`300`).
  - *Session & Task-Tree Ceilings:* `max_turns_per_session` (`50`), `max_wall_clock_seconds` (`1800`s active execution time), `max_session_cost_micros` (`10_000_000`, capped `<= max_task_cost_micros`), `max_rollovers_per_task` (`3`), `max_parallel_tool_calls` (`8`), `max_inline_tool_result_bytes` (`32 KiB`), `max_child_result_bytes` (`8 KiB`), `max_recent_proposals` (`10`), `max_task_wait_seconds` (`604800`s = `7d`), `max_child_session_wait_seconds` (`7200`s = `2h`).
  - *Autonomy Fan-Out, Timers & Escalation Caps:* `max_active_tasks_per_company` (`64`), `max_child_tasks_per_task` (`8`), `max_spinoff_tasks_per_session` (`4`), `max_spinoff_depth` (`3`), `max_agent_spinoffs_per_day` (`20`), `max_active_timers_per_agent` (`16`), `max_timers_scheduled_per_session` (`4`), `min_timer_delay_seconds` (`60`), `max_strategic_choice_per_task` (`1`), `max_pending_strategic_choices_per_company` (`3`), default `Proposal` TTLs (`external_action = 7d`, `gated_merge | strategic_choice | deadlock_retry = 14d`, `deadlock_reconcile = 30d`).
  - *Gateway, Sandbox, Blob & Import Bounds:* `gateway_connect_timeout_seconds` (`10`), `gateway_read_timeout_seconds` (`60`), `gateway_total_timeout_seconds` (`120`), `max_response_bytes` (`10 MiB`), `max_webhook_body_bytes` (`1 MiB`), `connector_circuit_breaker_failures` (`5`), `sandbox_max_vcpu` (`2`), `sandbox_max_memory_bytes` (`2 GiB`), `sandbox_max_disk_bytes` (`4 GiB`), `sandbox_max_pids` (`256`), `sandbox_max_output_bytes` (`1 MiB`), `max_blob_bytes` (`128 MiB`), `max_company_blob_bytes` (`10 GiB`), `max_import_bundle_bytes` (`256 MiB`), `max_import_git_objects` (`100_000`).
- Zero plaintext secrets in config files or startup diagnostics.

---

## 5. Operational & Incident Runbooks (Core & Self-Hosted)

1. **Backup, PITR, Long-Horizon Archival & Cross-Store Recovery:** Enable continuous PostgreSQL PITR, periodic Git snapshots, and `BlobStore` versioning (partitioning/archiving aged append-only `session_events` and `audit_log` slices strictly under the migrator DB role without breaking runtime append-only grants). Restore companies in `Company Pause`, verify `tasks.rollback_ref`, active `tasks.git_branch`, and staged `gated_merge` `proposals` branch/commit refs exist in `GitProvider` (flagging any branch caught in a snapshot gap for restart), then resume so `start == recover` converges cleanly without duplicating `External Actions`.
2. **Graceful Rolling-Deploy Drain (`SIGTERM`):** Workers stop claiming new sessions, let active atomic turn/tool boundaries settle within `graceful_drain_seconds` (default `30`s), and immediately release remaining leases (`running -> queued`, `lease_epoch + 1`, post-commit `Sandbox` teardown) so replacement replicas resume at `0s` gap.
3. **Emergency Containment Drill:**
   - Activate `POST /pause` (`0ms` kill switch—parks `running -> queued`, bumps `lease_epoch + 1`, destroys `Sandboxes` & ephemeral browser contexts; lease-independent settlement preserves in-flight receipts and pause-exempt `Waiting on you` alerts still fire).
   - Remove any compromised `Member` (`sourdough member remove` / `DELETE /members/{id}`), pause/retire rogue `Agents` (`POST /agents/{id}/pause|retire`), and revoke/rotate compromised `Secrets` (`DELETE /secrets/{id}` or `POST /secrets/{id}/rotate`) immediately (all permitted while paused!).
   - Reconcile any `External Actions` in `unknown` via `sourdough external-action reconcile` (`POST /external-actions/{id}/reconcile`, interactive auth for `financial`, permitted while paused).
   - Revert single bad workspace commits via `sourdough task undo` (`POST /tasks/{id}/undo`, `owner` interactive auth for governance paths), or restore multi-commit drift cleanly via `sourdough workspace restore` (`POST /workspace/restore`, `owner` interactive auth, non-force atomic commit, permitted while paused) or `PUT`/`DELETE /workspace/file` (`owner`).
4. **Secret Key Envelope Rotation:** Provision root KEK `V + 1`, re-wrap per-company DEKs in the background with zero downtime, verify decryption under `V + 1`, and retire KEK `V`.
