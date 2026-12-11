# Sovereign Device Identity, E2EE Remote Access, Agent Attribution & Server-Only Secrets

Sourdough enforces `WHITEPAPER.md` Law #2 (**Hard Boundaries, Never Good Intentions**) without delegating customer governance or credentials to any external vendor database: every `Company` verifies human authority directly inside its own Sovereign Node using **cryptographic Ed25519 Device Keys** (zero passwords, zero ambient session cookies, zero CSRF surface, and zero external SaaS login), tunnels remote Web and Mobile traffic over an open **end-to-end encrypted (`E2EE`) blind relay protocol** (`RemoteTransport`), gives every autonomous `Agent` an immutable ID and `slug`, and keeps 100% of company `Secrets` strictly server-side behind encrypted custody, versioned rotation, instant revocation, and full-payload scrubbing.

---

## 1. Sovereign Ed25519 Device Authentication & Signed Interactive Step-Up

Core **never** stores passwords, **never** issues ambient browser session cookies (structurally eliminating CSRF and cookie-key rotation ceremony), and **never** delegates company governance authority to an external multi-tenant SaaS auth database (`TASTE.md` §II):

| Flow | How It Works | Security Property |
|---|---|---|
| **Local Bootstrap (`sourdough up`)** | Automatically generates/loads the local operator's Ed25519 Device Key in the OS Keyring (or `~/.sourdough/device.key`, mode `0600`). Creating a `Company` (`POST /api/v1/companies`) enrolls that Device Public Key as initial `owner` and prints a one-time offline **Owner Recovery Key** (`owner_recovery_key_sha256` stored in `company`). Opening the local Web UI (`sourdough open`) consumes a single-use loopback bootstrap token to enroll the browser's non-extractable WebCrypto Ed25519 key in `member_devices`. | Works 100% offline in `< 1s` with zero external login and zero unauthenticated anonymous loopback endpoints. |
| **Multi-Device Pairing & Team Onboarding (`pairing_invites`)** | An existing `Member` runs `sourdough pair` (or clicks `"Link Device"`) to mint a short-TTL (`600s`) single-use cryptographic `pairing_invites` QR / pairing code (`target_member_id` for a new personal phone/browser, OR `invited_role` + `invited_display_name` when an `owner` invites a teammate). The new client generates its own non-extractable Ed25519 keypair (WebCrypto IndexedDB / iOS Secure Enclave / OS Keyring) and redeems the invite via `POST /pair` (`BEGIN IMMEDIATE` single-use CAS `WHERE consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now()`, uniform `401` on invalid/expired/replayed tokens, permitted while paused) to register its public key in `member_devices`. | Even an external relay operator cannot intercept pairing or mint unauthorized devices once the short-TTL invite is consumed. |
| **Per-Request Cryptographic Signing (Zero Cookies · Zero CSRF)** | Every authenticated `/api/v1/*` request carries `X-Sourdough-Device-Id`, `X-Sourdough-Timestamp` (UTC epoch seconds, bounded to `+-60s` clock skew), `X-Sourdough-Nonce` (unique per request, deduplicated in `idempotency_keys(scope_kind = 'auth_nonce')`), and `X-Sourdough-Signature` (Ed25519 signature over canonical `(company_id, method, path_and_query, timestamp, nonce, sha256(body))`). SSE streams use either signed `fetch()` streaming or a short-TTL (`30s`) single-use stream ticket minted by `POST .../events/ticket` (and over an E2EE Relay tunnel, frames multiplex directly over the authenticated Noise session). | Structurally immune to CSRF, cookie theft, and replay attacks; identical across loopback, Direct HTTPS, and E2EE Relay. |
| **Offline Owner Recovery** | If a solo founder loses all paired devices, `POST /recover` (permitted while paused) verifies an Ed25519 signature from the offline **Owner Recovery Key** (matching `company.owner_recovery_key_sha256`) over canonical `(company_id, timestamp [+-60s], nonce [single-use in idempotency_keys('auth_nonce')], new_device_public_key_ed25519)`, enrolls the replacement `owner` `Device`, optionally revokes lost devices, and logs `Audit` inside one `BEGIN IMMEDIATE` transaction. | Replay-proof zero-lockout recovery with zero third-party vendor backdoor required. |

### Consistent High-Privilege `owner` Signed Step-Up Guard (Zero 1-Request Escalation Bypass)
All privilege-elevating `owner` control-plane mutations—**`DELETE /companies/{id}`**, **`POST /companies/{id}/resume`**, **`POST`/`PATCH`/`DELETE /members`** and **`POST /pairing-invites`** (for `owner` or team invites), **`DELETE /devices/{id}`** (for another member's device), **`POST /agents`** and **`PATCH /agents/{id}`** (when widening narrowed `policy_json` or changing `sandbox_image`), **`PUT /policy`**, **`POST`/`PATCH /connectors`** (note: changing a secret-bearing connector's `endpoint` or `allowed_hosts` also requires revoking/re-binding attached `Secrets` so a repointed host cannot exfiltrate an existing credential), **`PUT`/`DELETE /workspace/file`** on governance paths (`COMPANY.md`, `.sourdough/**`), **`POST /workspace/restore`**, governance **`POST /tasks/{id}/undo`**, **`Secret` create/rotate/revoke**, **`financial` `POST /external-actions/{id}/reconcile`**, and **`owner`-scoped `financial_threshold` / `authority_expansion` / `strategic_choice` `Proposal` approvals**—require a **fresh, single-use signed interactive step-up challenge**:
1. The client calls `POST /api/v1/companies/{company_id}/auth/challenge` declaring the exact target `(method, path, body_sha256)` -> the Sovereign Node persists a short-TTL (`60s`) single-use challenge in `idempotency_keys(scope_kind = 'step_up_challenge')` and returns `{ challenge_id, nonce, expires_at }`.
2. After explicit human confirmation (Passkey/biometric prompt on mobile/desktop/web or interactive confirmation in `sourdough` CLI), a `step_up_capable = 1` `owner` `Device` signs `(company_id, challenge_id, nonce, method, path, body_sha256)` and submits it via `X-Sourdough-Step-Up-Challenge` + `X-Sourdough-Step-Up-Signature`.
3. The Sovereign Node verifies the signature against `member_devices.public_key_ed25519` (confirming active `owner` status and `revoked_at IS NULL`), consumes the challenge atomically (`403 step_up_required` on missing/expired/mismatched/replayed challenge), and persists `resolution_signature_ed25519` directly onto `proposals` for cryptographic non-repudiation.
4. *(Optional Enterprise Self-Host Federation:* Self-hosted enterprise deployments behind an internal reverse proxy may optionally synchronize team membership metadata externally, while retaining local Sovereign Node enforcement for every policy and approval.)*

---

## 2. Open Zero-Knowledge E2EE Remote Transport Protocol (`RemoteTransport`)

To let founders operate their Sovereign Company Node seamlessly from Web browsers and Mobile/Desktop apps anywhere in the world—behind home NATs or corporate firewalls with **zero open inbound ports** AND **zero plaintext exposure to any intermediate relay**—Core defines one open, vendor-neutral `RemoteTransport` seam:

```text
Remote Web / Mobile / CLI Client  <==== WSS (443) ====>  Stateless Blind Relay  <==== Outbound WSS (443) ====  Sovereign Node
  [Client Device Ed25519 Key]      [Opaque Ciphertext]    (Routes by node_id;      [Opaque Ciphertext]          [node.key Ed25519]
                                                           Zero Plaintext; Zero Company DB)
```

1. **Two Swappable Adapters:**
   - **`DirectTransport` (Zero External Dependency):** Loopback (`127.0.0.1:<port>` with strict loopback `Host` header allowlisting) or direct HTTPS / private overlay network (`https://sourdough.example.com`) using the exact same device-signed `/api/v1` protocol.
   - **`E2eeRelayTransport` (Outbound-Only Blind Relay):** The Sovereign Node opens one persistent **outbound-only Port 443 WebSocket (`WSS`)** to any compliant relay endpoint (self-hosted open-source relay or an external managed relay).
2. **End-to-End Authenticated Encryption (Noise Protocol Pattern):**
   - Paired clients and the Sovereign Node perform an authenticated **Noise (`IK` / `XX`) handshake** using **X25519** ephemeral + static keys bound to `company.node_public_key_ed25519` and `member_devices.public_key_ed25519`, deriving per-session **XChaCha20-Poly1305** (or **AES-256-GCM**) transport keys with strictly monotonic nonces and replay protection.
   - Every `/api/v1` HTTP request, response, and SSE frame multiplexes as encrypted binary frames strictly inside the E2EE tunnel.
   - **Zero-Knowledge Guarantee:** The relay routes solely by public `node_id` (hash of `node_public_key_ed25519`) and **mathematically cannot decrypt** `COMPANY.md`, `Memory`, `Skills`, `Proposals`, `Secrets`, or `Audit` logs—nor can a compromised relay forge a `Proposal` approval or policy edit without the founder's Device Key signature!
3. **Content-Free / E2EE Push Wake Signaling:**
   - When `Presence` transitions into `Waiting on you`, the Sovereign Node emits a **content-free wake signal** (`{ node_id, urgency: "waiting_on_you", event_id }`, or an E2EE preview ciphertext decryptable strictly on the paired native device) over `RemoteTransport` so mobile/desktop clients alert the founder immediately without leaking plaintext company content to push providers or relays.
4. **Honest Web E2EE Trust Boundary (`TASTE.md` §III):**
   - Native signed Desktop/Mobile apps and self-served local/VPS Web UIs verify code integrity locally. When loading the static Web UI (`apps/client/`) from a third-party hosted origin, browser execution inherently trusts the served JS bundle on load; founders requiring maximum endpoint assurance use the signed native Desktop/Mobile app or self-served Web UI over `DirectTransport`.

---

## 3. Immutable Agent Identity & Company-Level Owner Accountability

Autonomous `Agents` never share a founder's Device Key and never run as anonymous processes:

1. **Immutable `agent_id` (`agt_<uuidv7>`) & Immutable `slug`:** Both `agent_id` and `agents.slug` (`^[a-z0-9][a-z0-9-]{0,62}$`) stay immutable after creation (display `name`, `role_summary`, `model_preference`, `sandbox_image`, and narrowed `policy_json` remain editable), guaranteeing stable `agents/<slug>/memory.md` ownership. Every `Session`, Git commit, `External Action`, `Finding`, and `Audit` entry attributes the exact acting `agent_id`.
2. **Company-Level `owner` Accountability:** Every non-deleted `Company` retains at least one active `owner` with an active `Device` ([`platform/sovereignty.md`](../platform/sovereignty.md#1-sovereign-node-layout--switch-only-multi-company-experience)). Any `owner` may create, pause, resume, or retire any `Agent` cleanly—zero per-agent sponsor lock cascades. Retiring an `Agent` atomically pauses/cancels all its `active` `Triggers` so zero zombie triggers remain.

---

## 4. Server-Only Encrypted Secret Custody (`SecretStore`)

`Secrets` (LLM BYOK keys, `Connector` API tokens, external Git tokens, webhook signing keys) follow a strict zero-exposure lifecycle inside the Sovereign Node:

1. **Zero Plaintext in SQL, Git, Prompts, or Sandboxes:**
   - SQLite `secrets` stores strictly metadata (`secret_id`, `name`, `connector_id`, `store_ref`, `superseded_refs_json`, `version`, `revoked_at`).
   - Ciphertexts live strictly inside `SecretStore` (local OS keyring via `keyring` or per-company AES-256-GCM vault `<company_dir>/vault.enc` via `cryptography`, mode `0600`, or pluggable KMS envelope adapter for BYOC / dedicated cloud boxes).
   - `GET /api/v1/companies/{company_id}/secrets` is strictly `owner`-only and returns metadata only (write-only semantics).
2. **Just-In-Time Injection, Race-Safe Rotation & Crash-Safe Sweeping:**
   - Only `Gateway` (and `LlmGateway`) resolves `SecretStore` values in memory right before dispatching an authorized outbound request.
   - **Crash- & Race-Safe Rotation (`POST /secrets/{secret_id}/rotate` & Creation):** Before writing ciphertext to `SecretStore`, write-ahead register the unique candidate handle `<secret_id>@v<N+1>_<uuidv7>` inside `secrets.superseded_refs_json` (tagged `status: 'pending'`, `delete_after_at = now() + 300s`) in SQLite (`BEGIN IMMEDIATE`) so even a crash between the `SecretStore` write and the SQLite CAS commit leaves the handle tracked for cleanup. Next write ciphertext under that unique handle to `SecretStore`, then atomically update `secrets` via `version` CAS promoting the handle into `store_ref` and appending the prior `store_ref` into `superseded_refs_json` with a short in-flight grace window (`delete_after_at = now() + 60s`). On `409 version_conflict`, the losing caller safely deletes only its own unique `<uuidv7>` handle and removes its pending entry.
   - **Revocation (`DELETE /secrets/{secret_id}`):** Sets `secrets.revoked_at = now()`, broadcasts `secret.revoked` in-process, and immediately deletes the active ciphertext from `SecretStore` (clearing `store_ref = NULL` on success). In-flight retries re-verify `revoked_at IS NULL` before sending.
   - **Pause-Exempt Orphan & Revoked Sweeper:** Periodically sweeps `secrets` rows where `(revoked_at IS NOT NULL AND store_ref IS NOT NULL)` or `superseded_refs_json` entries have `delete_after_at <= now()`, deletes ciphertexts idempotently from `SecretStore`, and clears `store_ref` / prunes `superseded_refs_json`—guaranteeing zero crash-orphaned ciphertexts across every write window.

---

## 5. Centralized Output & Stream Scrubbing

External APIs occasionally echo credentials or signed URLs in error responses, and agents can accidentally copy values into files or logs. One canonical scrubber in `foundation/` runs **synchronously before persistence or emission** on all `session_events`, `workspace_write` and `capture_diff` Git commits, `BlobStore` uploads, `audit_log`, HTTP errors, SSE/relay frames (using a bounded sliding-window overlap buffer so secrets split across streaming token chunks cannot bypass redaction), and OTLP telemetry—redacting injected request secrets (raw, URL-encoded, JSON-escaped, Basic/Base64 forms), bearer headers, PEM keys, and signed credential parameters (`[REDACTED:secret]`).
