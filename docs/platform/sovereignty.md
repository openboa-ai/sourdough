# Sovereign Company Isolation, Multi-Company Switching & Lifecycle

Every `Company` in Sourdough is a **physically isolated Sovereign Node**—owning its own SQLite WAL ledger (`state.db`), Git `Workspace`, `BlobStore`, `SecretStore`, cryptographic `Node` identity, and `Members` & `Devices` registry. There is **no shared multi-tenant database**, no cross-company SQL table, and no external vendor custody of company data or governance truth.

A single human operator can still create, pair, and switch cleanly across **multiple `Companies`**—whether hosted together on one local machine (`~/.sourdough/companies/<company_id>/`), on a self-hosted VPS/VPC, or on dedicated single-tenant cloud boxes—using one personal **Ed25519 Device Key** inside the Web UI, native app, or `sourdough` CLI.

---

## 1. Sovereign Node Layout & Switch-Only Multi-Company Experience

```text
Human Client (Web UI · Native App · CLI)  ← Holds 1 personal Ed25519 Device Identity Keypair
  └── Single-Active-Company Switcher (views strictly ONE active Company at a time)
       ├── Company A (/<slug-a>/*)  → Local Daemon (~/.sourdough/companies/<cmp-a>/)
       ├── Company B (/<slug-b>/*)  → Self-Hosted VPS / BYOC VPC (via E2EE Relay or Direct HTTPS)
       └── Company C (/<slug-c>/*)  → Dedicated Single-Tenant Cloud Box (via E2EE Relay)
```

Each host mounts one lightweight host-level authorization file alongside one self-contained directory per `Company` (or one dedicated single-company container/MicroVM with `--single-company`):

```text
<data_dir>/
├── host.json         # Host-operator Ed25519 public key list (mode 0600; auto-seeded by `sourdough up`)
└── companies/<company_id>/
    ├── node.lock     # Exclusive advisory OS lock preventing dual-process writes to state.db
    ├── node.key      # Dedicated Ed25519 Node Identity keypair (mode 0600) for E2EE RemoteTransport
    ├── state.db      # Dedicated SQLite 3.45+ WAL operational ledger (single-company, zero shared tables)
    ├── workspace.git/# Dedicated standard bare Git Workspace (COMPANY.md, .sourdough/**, memory/**, skills/**)
    ├── blobs/        # Dedicated local BlobStore (or external per-company S3-compatible bucket via BlobStore port)
    └── vault.enc     # Dedicated local AEAD SecretStore (or OS keyring / KMS via SecretStore port)
```

- **Explicit Host-Operator Boundary & Zero Friction Creating Multiple Companies:** Host-scoped mutation routes (`POST /api/v1/companies`, `POST /api/v1/companies/import`) verify caller keys strictly against `<data_dir>/host.json` (or `RuntimeConfig.host_operator_public_keys`; automatically seeded with the local CLI Device Key on `sourdough up` and rejected `403` when `--single-company` already mounts a company), so a `viewer` of Company A on a shared VPS can never create arbitrary companies—while read-only `GET /api/v1/companies` accepts any active paired `Device` key (or `host.json` key) and returns strictly the mounted companies where that key holds an unrevoked `member_devices` row. Creating a `Company` allocates a fresh physically isolated company directory, generates its `node.key`, enrolls the caller's Device Public Key as initial `owner`, and prints the one-time offline Owner Recovery Key—appearing immediately in the client's Company Switcher.
- **Single-Active-Company Switch Invariant & Collision-Safe Node Routing:** Every client paired-company profile is keyed authoritatively by `node_id` (`sha256(node_public_key_ed25519)`), routing cleanly to `/<slug>/*` when unique or `/<slug>~<node_short>/*` whenever two paired nodes share a slug (such as a moved `moved_backup` local copy alongside its live 24/7 cloud box). Every company workspace operates strictly inside **one active `Company` at a time**—never displaying two companies' queues or metrics side-by-side.
- **Synchronous Teardown on Switch:** Switching companies synchronously closes the prior company's SSE stream (or E2EE relay channel subscription), purges prior company client caches with zero grace window, and re-binds all subsequent API calls strictly to the newly selected Company Node endpoint and `company_id`.
- **Race-Free Mandatory `owner` Invariant:** Every non-deleted `Company` MUST retain at least one active `Member` with `role = 'owner'` holding at least one unrevoked `Device`. Inside `BEGIN IMMEDIATE`, revoking/demoting an `owner` or revoking their last active `Device` fails closed (`409 Conflict`) unless another active `owner` with an unrevoked `Device` remains—guaranteeing unbroken sovereign accountability.

---

## 2. Physical Isolation Across Five Boundaries

Because isolation is **physical** rather than shared-table logical filtering, an entire class of multi-tenant query-predicate, pooler-cache, and privilege-escalation bugs cannot exist in Core:

| Boundary | Hard Physical Isolation Mechanism | Failure Mode Eliminated |
|---|---|---|
| **1. Operational State (SQLite 3.45+ WAL)** | Dedicated `state.db` file per `Company` guarded by exclusive `node.lock`, `PRAGMA foreign_keys = ON`, `STRICT` tables, `BEGIN IMMEDIATE` write serialization, and append-only `RAISE(ABORT)` triggers ([`storage.md`](storage.md)). | Cross-company SQL leaks, missing `WHERE company_id`, connection-pool bleed, and RLS bypass bugs. |
| **2. Files (`GitProvider`)** | Dedicated standard Git `Workspace` repository (`workspace.git/`) per `Company`; zero shared repositories between companies ([`workspace.md`](workspace.md)). | Cross-company file reads, branch collisions, or history leaks. |
| **3. Artifacts (`BlobStore`)** | Dedicated per-company `blobs/` directory or per-company encrypted bucket/prefix verified strictly against the active company scope. | Cross-company dataset, screenshot, or tool-output exfiltration. |
| **4. Compute (`SandboxProvider`)** | Lazy, ephemeral, zero-secret, air-gapped (`network = off`) `Sandbox` mounted strictly to one `Task` branch (plus explicitly authorized read-only `/blobs/<id>` inputs); destroyed on session pause, cancel, or completion ([`agent-runtime/sandbox.md`](../agent-runtime/sandbox.md)). | Residual disk/process/memory leaks across companies or sessions. |
| **5. Secrets, Identity & Events** | Dedicated per-company `SecretStore` namespace/vault, dedicated per-company `node.key` E2EE identity & `members`/`member_devices` registry, and strictly per-company in-process SSE event bus. | Cross-company credential access, forged remote approvals, or SSE event bleed. |

---

## 3. Company Lifecycle (`active` · `Company Pause` · `deleted`)

| State / Flag | Behavior | Transition Rules |
|---|---|---|
| **`active`** (`paused = 0`) | Normal autonomous operation: `Triggers` fire, `Sessions` execute, `Gateway` dispatches allowed actions. | Created atomically by initializing `<company_dir>` (`node.lock`, `node.key`, migrated `state.db`, default `Policy` & `Budget`, initial `owner` `Member` & `Device`, offline Owner Recovery Key, and starter Git `Workspace`). |
| **`Company Pause`** (`paused = 1`) | **Instant (`0ms`) human emergency kill switch:** active `Sessions` abort their worker coroutines immediately, destroy attached `Sandboxes`, release leases (`lease_epoch + 1`), and park cleanly (`running -> queued` at `$0` idle, skipped by schedulers while paused); autonomous `Gateway` calls fail closed and `Triggers` stop firing. Lease-independent settlement still records in-flight receipts, landed `main` merges, and partial spend; all durable data stays intact so work resumes cleanly via `start == recover`. *(Operating budget exhaustion uses `$0`-idle `not_before_at` deferral rather than flipping manual `Company Pause`.)* | May be activated by any `owner` or `operator`; may be resumed **only** by an `owner` with signed interactive step-up confirmation. |
| **`deleted`** | Terminal state. Fails closed (`409 active_external_actions_unresolved`) if any `external_actions` row has `status IN ('executing', 'unknown')`, preserving financial and audit evidence until settled/reconciled. Otherwise executes one synchronous `BEGIN IMMEDIATE` transaction flipping `paused = 1` and `status = 'deleted'`, revoking all `member_devices` and `pairing_invites`, cancelling active `Triggers`, `Sessions` (`lease_epoch + 1`), pending `Proposals`, pending merge fulfillments (`fulfillment_status = 'cancelled'`, `fulfillment_lease_epoch + 1`), and un-dispatched `External Actions` (`held -> cancelled`), disconnecting `RemoteTransport`, and returning `202 Accepted`. An idempotent background purge then destroys active `Sandboxes`, purges `Secrets`, `BlobStore` artifacts, Git `Workspace`, and deletes `<company_dir>`. | Executable **only** by an `owner` with signed interactive step-up confirmation and explicit slug confirmation (`X-Confirm-Company-Slug` header); irreversible and idempotent across retries. |

---

## 4. Zero Commercial Plumbing in Core

- **Zero SaaS Accounts, Quotas, or Billing in Core:** Open-source Core imposes zero artificial limits on company count, member count, device count, or agent count, and contains zero SaaS login, multi-tenant fleet scheduler, or billing code.
- **Commercial Infrastructure Outside Core:** Separate private hosting infrastructure provides optional commercial convenience—such as a managed blind `E2EE` relay, push-wake routing, 1-click BYOC provisioning, or dedicated 1:1 single-tenant 24/7 cloud boxes running unmodified Core—without ever storing company data or governance truth in a shared vendor database.
