# Trust & Isolation

**Purpose:** Assume that autonomous employees execute untrusted code, encounter adversarial external content (indirect prompt injection), and can experience compromised dependencies—and enforce containment at kernel, network, and server boundaries rather than relying on model compliance.

---

## 1. Threat Model & Hard Defenses

| Threat Class | Enforced Defense (Never Prompt-Only) |
|---|---|
| **Host Escape / Cross-Instance Bleed** | Plane 2 runs inside kernel-isolated containers/microVMs (`SandboxRuntime`) with zero host mounts, isolated `SOURDOUGH_DATA_DIR`, and startup `reconcile_orphans(instance_id, active_run_token)` strictly scoped to `(sourdough.instance_id, sourdough.run_token)`. Control Plane never mounts raw `/var/run/docker.sock` directly (uses restricted `socket_proxy_url`). |
| **Credential Exfiltration from Sandbox** | Plane 2 holds zero LLM keys, zero OAuth refresh tokens, zero connector credentials, and zero Git tokens. Only a short-lived in-memory 256-bit `ShiftToken` (SHA-256 digest stored) is injected and revoked synchronously on exit, pause, or restart. |
| **Direct Data Exfiltration / Unauthorized Egress** | Default-deny Plane 2 egress permits strictly one destination: Plane 1 `:8000` (`sandbox_proxy`). Plane 2 has zero TCP reach to `:8080` (`admin_ingress`) and zero direct internet access. |
| **Stale Callback / Zombie Shift Replay** | Every shift carries a monotonic `fencing_token`. Any callback with an older token fails closed with `409 shift_fenced`. |
| **DNS Rebinding, Proxy & Path-Traversal SSRF** | Plane 1 outbound connector HTTP uses `SsrfPooledTransport` (`httpcore.AsyncConnectionPool` + `SsrfPinningNetworkBackend`) with `trust_env=False` unconditionally (immune to `HTTP_PROXY`/`HTTPS_PROXY` bypass). It resolves DNS once, blocks loopback/private/link-local/CGNAT/metadata/IPv4-mapped IPv6 ranges, pins the TCP socket to the validated IP while preserving TLS SNI + X.509 verification, disables redirects by default, and rejects `/`, `\`, `..`, `%2f`, `%5c`, null bytes, and empty segments during HTTP `{param}` path interpolation. |
| **MCP Tool Rug Pulls & Webhook Forgery** | Two-step SHA-256 schema pinning (`expected_pins`) fails closed on drift (`409 SchemaDriftError`) with TTL pin cache invalidation on `notifications/tools/list_changed` and Board sync. Webhooks verify HMAC over exact raw bytes with `hmac.compare_digest` and `<= 300s` replay window. |
| **Indirect Prompt Injection** | External connector calls, connector **error** envelopes, `connector.view`, `view.render` (`connector_view` blocks), and `artifact.read` reads of connector-origin spills stamp top-level `meta.provenance = {"trust": "untrusted_external", "source": "connector:<name>"}`, backed by the non-refusing `32 KiB` Delivery Budget, hard server IAM walls, fail-closed `company.external_effect_policy` defaults (`external_commit="require_approval"`, `financial_commit="deny"`), and Separation of Duties. |
| **Secret Leakage to Logs, Git, or Audit** | `foundation/scrubbing.py` scrubs all logs, OTLP telemetry, JSONL transcripts, `audit_log` rows, `delivery_spill` blobs before persisting (`0o600`, `O_NOFOLLOW`, owner-isolated, excluded from portable export), and Git `pre-receive` pushes. `config.json` rejects `__SOURDOUGH_REDACTED__` sentinels on write. Pending OAuth 2.1 PKCE flows persist in `0o600` `O_NOFOLLOW` files under `<data_dir>/state/oauth_pkce/` (atomic unlink consume, 600s TTL, excluded from SQLite, `SecretStore`, and portable export in `company/admin/bootstrap.py`). |
| **Unauthorized Tool & View Discovery** | Resource-, effect-class-, ledger-authority-, and ABAC-aware IAM partial evaluation (`ActionCandidate`) filters `/v1/actions`, `sd describe`, `connector.list`, and Layer 1 prompts fail-closed before tool names reach employees. Plane 1 `AppViewRegistry` enforces per-block `connector.view` IAM checks for non-Board actors and restricts `core_metric` blocks to an explicit allowlist. |
| **Premature Irreversible External Authority** | Registering or promoting any connector to `ledger_authority="authoritative"`, OR elevating `company.external_effect_policy.{external_commit, financial_commit}` to `"allow"`, enforces the Plane 1 Readiness **`L5`** hard gate (`409 precondition_failed` below L5; overridable only by an audited Board request with `override_readiness_gate=true` + `override_reason` logged to `audit_log` and `operational_signals`). |

---

## 2. Operational Pause (Emergency Kill Switch)

`OperationalPauseService` (`company/governance/pause.py`) lives **outside IAM tables** in `<data_dir>/state/pause_state.json` so operators can halt incidents immediately even under database contention:

- **Scopes:** `company:all`, `agent:<id>`, `connector:<name>`.
- **Immediate Effect (`0ms`):** Engaging pause via `POST /v1/admin/pause` (`sourdough pause`) synchronously revokes matching in-memory `ShiftToken`s, fails closed (`503 paused`) across `:8000` actions/LLM/Git proxy and `:8080` webhook/stream ingress, halts dispatch, and kills active sandboxes on emergency steer.
- **Resume:** `DELETE /v1/admin/pause/{scope}` (`sourdough resume`) lifts the scope; recurring timers coalesce missed runs rather than firing a backlog storm.
