# Deployment Profiles, Repository Boundaries & Portability

**Local, Self-Hosted VPS/BYOC, and Dedicated Single-Tenant Cloud Boxes run the exact same Sovereign Node binary.** Open-source Core (`openboa-ai/sourdough`) contains **zero SaaS account/login logic, zero shared multi-tenant database or RLS plumbing, zero billing tables, zero paywalled security controls, and zero cloud-vendor SDKs**. Every deployment runs unmodified `sourdough-server` over dedicated per-company embedded SQLite 3.45+ WAL (`state.db`), device-key cryptographic auth (`Ed25519`), and the **Six Swappable Infrastructure Ports** ([`architecture/system.md`](../architecture/system.md#4-open-core-boundary--six-swappable-infrastructure-ports)).

This guarantees a **1-second local-first start (`sourdough up`)** AND seamless, lossless transition to 24/7 always-on execution on a user-owned VPS/VPC or a dedicated single-tenant cloud box whenever the founder wants continuous operation with the laptop closed or elastic compute and storage beyond local hardware limits.

---

## 1. Long-Term Repository & Documentation Separation (Zero Forking, Zero Drift)

To keep open-source Core, optional commercial 24/7 hosting/relay infrastructure, and user company workspaces cleanly decoupled over years:

| Repository Layer | Visibility | Strict Ownership (Code & Documentation) | Strictly Excluded |
|---|---|---|---|
| **1. `openboa-ai/sourdough` (Core — This Repo)** | Public OSS | Single-company Sovereign Node engine (`foundation/`..`api/`), embedded SQLite 3.45+ WAL migrations, `sourdough` CLI, static Web UI (`apps/client/`), local & self-hosted 6-Port adapters (including the open outbound `E2EE` Relay client protocol), single `sourdough-server` OCI image, importable **`sourdough-contracts`** adapter test suite, evergreen architecture specs (`docs/`), and the vendor-neutral External Box & Relay Integration Contract (§2.3). | Commercial login/account tables, billing/credits/subscriptions, relay server / fleet orchestrator internals, WAF/anti-abuse rules, cloud-vendor SDKs/IaC, single-industry vertical schemas. |
| **2. External Commercial Cloud / Relay Repo** *(Separate Private Repo)* | Private | Pins Core strictly by immutable SemVer release (`sourdough-core==vX.Y.Z` / image `@sha256:`)—**never forks Core**. Owns commercial accounts/billing, stateless blind `E2EE` Relay & push-wake routers, 1-click BYOC provisioners and dedicated 1:1 single-tenant 24/7 cloud box orchestration (launching unmodified Core per company—never storing company data or governance in a shared vendor DB), optional ZDR LLM credit proxy, IaC, and commercial runbooks. | Copying or patching Core domain logic locally; storing plaintext company data or governance truth in a shared vendor DB. |
| **3. Company Workspaces** *(Per-Company Git Repos)* | Private *(User-Owned)* | Standard Git `Workspace` (`COMPANY.md`, `.sourdough/**`, `memory/**`, `agents/*/memory.md`, `skills/**`, deliverables, domain `sandbox_image` builds, and domain `Connectors`). | Any coupling back into Core schemas, APIs, or navigation. |

---

## 2. Three Deployment Profiles & External Box/Relay Integration Contract

### 2.1 Profile 1 — Local-First Sovereign Node (`sourdough up`)
Single-command offline-capable local deployment mounting one or more physically isolated company directories under `~/.sourdough/companies/<company_id>/`:
- **Zero-Login `< 1s` Bootstrap & Sleep-Safe `cron` Recovery:** `sourdough up` acquires exclusive per-company `node.lock`, runs idempotent SQLite WAL migrations on each `<company_dir>/state.db`, advances any past-due `cron` triggers unconditionally to `next_occurrence_strictly_after(now())` on startup/laptop-sleep wake (zero backlog storms; one-shot `timer` triggers fire once cleanly), generates/loads the local Ed25519 Device Key, and binds Server + static Web UI to `http://127.0.0.1:4310` (`--port`) with strict loopback `Host` header allowlisting.
- **Optional Remote Access Behind Home NAT:** Running `sourdough relay connect <relay-url>` attaches an outbound-only `E2EE` Relay tunnel (`WSS 443`) so paired Web/Mobile clients access local companies remotely with zero open ports—while remaining 100% honest that execution pauses whenever the laptop sleeps.
- **Local Six-Port Bindings:**
  - **`GitProvider`:** Local bare Git repository (`Dulwich`) under `<company_dir>/workspace.git/`.
  - **`BlobStore`:** Local content-addressed directory under `<company_dir>/blobs/` (`artifacts/` + 30d-TTL `ephemeral/`).
  - **`RemoteTransport`:** Loopback `DirectTransport` (`127.0.0.1`) + optional outbound `E2eeRelayTransport` (`WSS 443`).
  - **`SandboxProvider`:** Hardened local Docker OCI container (`--network=none`; fails closed on `sandbox_exec` if unavailable).
  - **`SecretStore`:** Local OS keyring (`keyring`) or per-company AES-256-GCM vault (`<company_dir>/vault.enc`, mode `0600`).
  - **`LlmGateway`:** Direct official async provider SDKs (`anthropic-native`, `openai-native`, `google-native`, `openai-compat`) via company BYOK `Secrets` or user-configured OpenAI-compatible endpoints.
  - *Isolated Browser (Optional Standard MCP `Connector`):* Official `@playwright/mcp` in an isolated zero-workspace, zero-secret container with L3/L4 non-public-IP egress blocking and per-session browser context teardown.

### 2.2 Profile 2 — Self-Hosted 24/7 VPS or BYOC VPC
Runs the unmodified `sourdough-server` image 24/7 inside user-owned infrastructure (from a single Linux VPS to a private enterprise VPC):
- **Single-Writer Per Company + Continuous PITR Backup:** Mounts persistent storage for `<data_dir>/companies/<company_id>/` (hosting 1 or N physically isolated companies under exclusive `node.lock`). Pairs `state.db` with continuous SQLite WAL replication (e.g., streaming WAL frames to user-owned S3-compatible object storage for 1-second PITR) and encrypted remote Git mirroring.
- **Self-Hosted Six-Port Bindings:**
  - **`GitProvider`:** Local bare Git volume (`Dulwich`) + optional encrypted remote Git/object-store mirror.
  - **`BlobStore`:** Persistent volume or user-owned S3-compatible object store (scaling datasets independently of local VM disk).
  - **`RemoteTransport`:** Direct HTTPS behind user TLS/overlay proxy (`DirectTransport`) AND/OR outbound-only `E2eeRelayTransport` (`WSS 443`, zero open inbound ports).
  - **`SandboxProvider`:** Host-isolated air-gapped **MicroVM or user-space-kernel** runtime (`network = off`; shared-kernel standard containers fail closed at startup in `ENV=production`). **NEVER mount `/var/run/docker.sock` inside the secret-holding `sourdough-server` container** (`PRINCIPLES.md` #4).
  - **`SecretStore`:** Local AEAD vault (`vault.enc`) or pluggable customer KMS/vault adapter implementing `SecretStore`.
  - **`LlmGateway`:** Identical official async provider SDKs via company BYOK `Secrets` or user-configured/in-VPC endpoints.

### 2.3 Profile 3 — Vendor-Neutral Dedicated Single-Tenant Box & Relay Contract
Any external commercial host (including a separate private cloud repository) offering 1-click 24/7 Sovereign Boxes and/or a managed blind `E2EE` Relay attaches strictly **around** unmodified Core—never storing company data or governance in a shared vendor database. Conformance requires four contracts:

1. **Physical 1-Company-Per-Box Isolation (`--single-company`) & `sourdough-contracts` Parity:** Each dedicated 24/7 company runs inside its own isolated container/MicroVM mounting its own encrypted persistent volume (`state.db` + `workspace.git/` + `node.key`) and dedicated per-company `BlobStore` prefix, verified against `sourdough-contracts` across all **Six Swappable Infrastructure Ports** (`GitProvider`, `BlobStore`, `RemoteTransport`, `SandboxProvider` [MicroVM / user-space-kernel, `@sha256:` pinned, `network = off`, `$0` idle], `SecretStore` [dedicated encrypted vault / KMS envelope], `LlmGateway` [BYOK and/or optional pre-configured ZDR endpoint]).
2. **Stateless Blind `E2EE` Relay & Scale-to-Zero Wakeup Contract:**
   - Any compliant relay authenticates the Sovereign Node via `"sourdough-relay-register-v1"` Ed25519 challenge-response and routes strictly opaque Noise-encrypted frames by public `node_id`—**zero plaintext inspection of company API/SSE traffic, zero company DB storage, and zero governance authority** *(raw third-party inbound HTTP webhook pass-through, when opted in, is non-E2EE in transit while retaining Sovereign-Node-only HMAC verification)*.
   - Idle 24/7 boxes may optionally suspend compute to `$0` idle **strictly when `company.status <> 'deleted'`, zero non-null `sessions.sandbox_id` handles exist, zero `external_actions.status = 'executing'` exist (regardless of `company.paused`, ensuring in-flight lease-independent receipt settlement completes before suspend or guided move), zero pending secret sweeps (`(status = 'revoked' AND store_ref IS NOT NULL)` or `status = 'pending'` or non-empty `superseded_refs_json`) exist, AND (when `company.paused == 0`) zero `running` or claimable `queued` `Sessions` and zero active-agent `proposals.fulfillment_status = 'pending'` (claimable or actively leased) exist**—relying on the external box supervisor to wake the box cleanly on (a) the node's next declared wake timestamp (`min(triggers.next_fire_at, sessions.wait_expires_at, sessions.not_before_at, sessions.lease_expires_at, proposals.expires_at, proposals.fulfillment_lease_expires_at, min_superseded_secret_delete_after_at)`), (b) an incoming `E2EE` Relay client connection, or (c) a verified inbound webhook wake. Inside the running box, Core's single built-in node scheduler owns all seven periodic duties cleanly (`start == recover`):
     1. Due `triggers.next_fire_at`,
     2. Due `sessions.wait_expires_at` (`session_wait` timeouts),
     3. Due `sessions.not_before_at` (operating budget and P3 learning deferrals),
     4. Expired pending `proposals.expires_at`,
     5. Expired `sessions.lease_expires_at` and pending gated-merge `proposals.fulfillment_status = 'pending'` (`fulfillment_lease_expires_at`),
     6. Deterministic `$0`-LLM OS anomaly sensors and pause-exempt edge-triggered outbound `Waiting on you` `channel` & `RemoteTransport` wake escalations (plus optional founder-opted `'periodic_briefing'` dispatches), and
     7. Pause-exempt hygiene sweepers (orphan `sandbox_id` with `60s` creation-age grace, revoked/superseded `secrets`, expired `idempotency_keys` & `pairing_invites`, aged `triggers(status = 'fired')`, stale `task/<task_id>` Git branches for terminal `done | cancelled` tasks, `BlobStore` `ephemeral/` objects past their 30-day TTL, and `company.status = 'deleted'` purge).
3. **Continuous Encrypted WAL PITR & Zero-Lock-In Ejectability:** Every dedicated cloud box runs continuous encrypted SQLite WAL replication (1-second PITR) + encrypted Git backup and exposes full `GET /export?mode=snapshot` so founders can move their entire company back to local or BYOC infrastructure at any moment with zero lock-in.
4. **Zero-Downtime Upgrade & Zero-Content Ops Observability:**
   - Apply graceful `SIGTERM` drain (`graceful_drain_seconds`, default `30`s) before swapping container images; additive SQLite migrations run automatically on startup so rolling back to `N-1` never requires destructive DB downgrades.
   - Emit strictly **Zero-Content `OTLP` telemetry** (structured IDs `company_id`/`task_id`/`session_id`/`trace_id`, latencies, error codes, and SLO signals—**zero prompts, `COMPANY.md`, `Memory`, `Proposals`, or `Secrets`**). `/healthz` reports process liveness; `/readyz` fails closed on SQLite WAL, `GitProvider`, `BlobStore`, `RemoteTransport`, and schema-version compatibility everywhere (and additionally fails closed on `SandboxProvider` in `ENV=production`, reporting sandbox status as a non-blocking readiness diagnostic locally).

---

## 3. Seamless Local <-> VPS / BYOC / Cloud Box Portability (`export`, `import` & Guided `move`)

Because every `Company` is one physically self-contained directory, moving between local `sourdough up`, a self-hosted VPS/VPC, and a dedicated single-tenant cloud box requires zero proprietary migration scripts and never causes split-brain double execution:

1. **Two Portable Export Modes (`GET /api/v1/companies/{company_id}/export`, `owner`, permitted while paused):**
   - **`mode=declarative` (Clean Clone / Fork Bundle):** Standard Git `Workspace` archive + durable non-ephemeral `BlobStore` artifacts & `artifacts_manifest.json` + declarative `company.json` (`bundle_schema_version: 1`: policy with portable `default_agent_slug`, agents, connectors, triggers, and scrubbed anonymized `taste_precedents` from resolved `proposals` — zero secrets, zero raw SQL run traces).
   - **`mode=snapshot` (Lossless Full-Node Migration — Strictly While `company.paused == 1` With Zero `executing | unknown` Actions):** Includes everything in the company's Git `Workspace`, durable `BlobStore` artifacts + manifest, AND a consistent SQLite Online Backup snapshot of `state.db` (preserving full tasks, sessions, proposals, findings, members/devices, and append-only audit history losslessly — **zero plaintext `Secrets` and zero raw private `node.key` exported**; `Secrets` are re-bound cleanly at the destination and `node.key` is rotated deterministically on import below).
2. **Hardened Import (`POST /api/v1/companies/import`, Host-Operator Key in `host.json`):**
   - Enforces hard operator bounds (`RuntimeConfig.max_import_bundle_bytes` [default `256 MiB`, `413` on overflow; streaming chunked transfer supported for larger `snapshot` migrations], `max_import_git_objects` [default `100_000`], strict `bundle_schema_version` validation, SHA-256 verification of every `artifacts_manifest.json` blob, SQLite `PRAGMA integrity_check` on snapshot DBs, rejecting symlinks, submodules, and Hard-Denied paths before writing, failing `409 company_exists` if `company_id` already exists on target, with atomic cleanup on failure).
   - Initializes an isolated target `<company_dir>` with a **fresh Ed25519 `node.key`** (mode `0600`) in **`paused = 1`** state and updates `company.node_public_key_ed25519` atomically to match the newly generated `node.key`:
     - *In `declarative` mode:* Allocates a fresh `company_id`, enrolls the importing host-operator `Device` as initial `owner`, generates and returns a fresh one-time offline **Owner Recovery Key**, resolves slugs deterministically to newly allocated UUIDs, and commits `memory/imported-taste-precedents.md`.
     - *In `snapshot` mode:* Preserves existing `company_id`, `members`/`member_devices`, and historical records; if the caller's pubkey already exists in snapshot `member_devices`, strictly requires it to be an active `owner` (`403` otherwise—never auto-escalating a `viewer`/`operator`/`revoked` key!); atomically transitions previously `active` `secrets` rows to `status = 'awaiting_rebind'`, `store_ref = NULL`, `superseded_refs_json = '[]'` (never auto-revoked by the sweeper while awaiting owner re-bind via `POST /secrets/{id}/rotate`!) and marks any in-flight `status = 'pending'` rows `status = 'revoked'`, `revoked_at = now()`, `superseded_refs_json = '[]'`, clears transient source-host handles (`sessions.sandbox_id`, `sandbox_created_at`, `lease_holder`, `lease_expires_at`, `fulfillment_lease_holder`, `fulfillment_lease_expires_at`, and `idempotency_keys` `'auth_nonce'`/`'step_up_challenge'` rows); and returns a Node-Identity Rotation Receipt `{ company_id, old_node_public_key_ed25519, new_node_public_key_ed25519, new_node_id }` so the old paused source host's `node.key` can never impersonate the destination on `RemoteTransport`.
3. **Split-Brain-Safe Guided Move (`sourdough company move --to <target>` / Web `"Move to 24/7 Box"`):**
   - Built strictly on top of `/pause`, `/export`, `/import`, `/secrets`, `/relay`, and `/resume` (zero extra server state):
     1. **Pause the source `Company` first (`POST /pause`)** to fence all new autonomous dispatches and prevent split-brain double execution; wait for any in-flight `executing` `External Actions` to settle lease-independently and verify **zero** `executing | unknown` actions remain.
     2. Streams source `/export?mode=snapshot` (or `declarative`) directly into target `/import`, receiving the target's rotated `new_node_public_key_ed25519` / `new_node_id`.
     3. Re-binds the moving client's local pinned `node_public_key_ed25519` & `RemoteTransport` endpoint to the target's rotated identity (marking the paused local source profile explicitly as `moved_backup` so slug routing never collides, and surfacing a re-bind notice/QR for any other paired `member_devices`), renders the exact checklist of missing `Secrets` (omitting LLM BYOK if the target uses a pre-configured `LlmGateway` endpoint) and any external `channel` inbound webhook URLs to repoint.
     4. Resumes the target (`POST /resume` with `owner` signed step-up) while leaving the source safely `paused` (and detached via `DELETE /relay`) as an intact local backup.

---

## 4. Configuration & Startup Fail-Closed Discipline (`RuntimeConfig`)

Configuration parses once at the Composition Root into an immutable typed `RuntimeConfig` rejecting unknown or contradictory fields fail-closed:
- Fails closed if plain-HTTP loopback `Connectors` are enabled on any non-loopback bind address (`!= 127.0.0.1 / ::1`) or in `ENV=production` (non-loopback `DirectTransport` requires TLS `1.2+`), OR if an `ENV=production` deployment attempts to run shared-kernel standard containers instead of MicroVM or user-space-kernel isolation, OR uses mutable non-digest OCI image tags.
- **Canonical `RuntimeConfig` Safety Defaults (Single Authoritative List — Never Company-Editable in `company.policy_json`):**
  - *Compute & Shutdown:* `sandbox_compute_second_micros` (`0` locally; deployment rate card when metered), `graceful_drain_seconds` (`30`).
  - *Session & Task-Tree Ceilings:* `max_turns_per_session` (`50`), `max_wall_clock_seconds` (`1800`s active execution time), `max_session_cost_micros` (`10_000_000`, capped `<= max_task_cost_micros`), `max_rollovers_per_task` (`3`), `max_parallel_tool_calls` (`8`), `max_native_search_calls_per_turn` (`5`), `max_inline_tool_result_bytes` (`32 KiB`), `max_child_result_bytes` (`8 KiB`), `max_recent_proposals` (`10`), `max_task_wait_seconds` (`604800`s = `7d`), `max_child_session_wait_seconds` (`7200`s = `2h`).
  - *Autonomy Fan-Out, Timers & Escalation Caps:* `max_active_tasks_per_company` (`64`), `max_child_tasks_per_task` (`8`), `max_spinoff_tasks_per_session` (`4`), `max_spinoff_depth` (`3`), `max_agent_spinoffs_per_day` (`20`), `max_active_timers_per_agent` (`16`), `max_timers_scheduled_per_session` (`4`), `min_timer_delay_seconds` (`60`), `max_strategic_choice_per_task` (`1`), `max_pending_strategic_choices_per_company` (`3`), default `Proposal` TTLs (`external_action = 7d`, `gated_merge | strategic_choice | deadlock_retry = 14d`, `deadlock_reconcile = 30d`).
  - *Gateway, Sandbox, Blob & Import Bounds:* `gateway_connect_timeout_seconds` (`10`), `gateway_read_timeout_seconds` (`60`), `gateway_total_timeout_seconds` (`120`), `max_response_bytes` (`10 MiB`), `max_webhook_body_bytes` (`1 MiB`), `connector_circuit_breaker_failures` (`5`), `sandbox_max_vcpu` (`2`), `sandbox_max_memory_bytes` (`2 GiB`), `sandbox_max_disk_bytes` (`4 GiB`), `sandbox_max_pids` (`256`), `sandbox_max_output_bytes` (`1 MiB`), `max_blob_bytes` (`128 MiB`), `max_company_blob_bytes` (`10 GiB` locally; host-configurable per box), `max_import_bundle_bytes` (`256 MiB`), `max_import_git_objects` (`100_000`).
- Zero plaintext secrets in config files or startup diagnostics.

---

## 5. Operational & Incident Runbooks (Core & Self-Hosted)

1. **Backup, Continuous PITR & Cross-Store Recovery:** Enable continuous SQLite WAL replication to object storage (1-second PITR), periodic encrypted Git mirror snapshots, and `BlobStore` versioning. Restore companies in `Company Pause`, run `PRAGMA integrity_check`, verify `tasks.rollback_ref`, active `tasks.git_branch`, and staged `gated_merge` `proposals` branch/commit refs exist in `GitProvider` (flagging any branch caught in a snapshot gap for restart), then resume so `start == recover` converges cleanly without duplicating `External Actions`.
2. **Graceful Upgrade Drain (`SIGTERM`):** The node stops claiming new sessions, lets active atomic turn/tool boundaries settle within `graceful_drain_seconds` (default `30`s), and immediately releases remaining leases (`running -> queued`, `lease_epoch + 1`, post-commit `Sandbox` teardown) so the restarted binary resumes at `0s` gap.
3. **Emergency Containment Drill:**
   - Activate `POST /pause` (`0ms` kill switch—parks `running -> queued`, bumps `lease_epoch + 1`, destroys `Sandboxes` & ephemeral browser contexts; lease-independent settlement preserves in-flight receipts and pause-exempt `Waiting on you` alerts still fire).
   - Revoke any compromised `Device` (`sourdough device revoke` / `DELETE /devices/{id}`), remove any compromised `Member` (`sourdough member remove` / `DELETE /members/{id}`), pause/retire rogue `Agents` (`POST /agents/{id}/pause|retire`), and revoke/rotate compromised `Secrets` (`DELETE /secrets/{id}` or `POST /secrets/{id}/rotate`) immediately (all permitted while paused!).
   - Reconcile any `External Actions` in `unknown` via `sourdough external-action reconcile` (`POST /external-actions/{id}/reconcile`, signed step-up for `financial`, permitted while paused).
   - Revert single bad workspace commits via `sourdough task undo` (`POST /tasks/{id}/undo`, `owner` signed step-up for governance paths), or restore multi-commit drift cleanly via `sourdough workspace restore` (`POST /workspace/restore`, `owner` signed step-up, non-force atomic commit, permitted while paused) or `PUT`/`DELETE /workspace/file` (`owner`).
4. **Secret Key Envelope & Node Key Rotation:** Provision root KEK `V + 1`, re-wrap per-company DEKs in the background with zero downtime, verify decryption under `V + 1`, and retire KEK `V`. Lost founder devices recover cleanly via `POST /recover` using the offline Owner Recovery Key.
