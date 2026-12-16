# Headless API, CLI & Deployment Profiles

Every capability in Sourdough is headless-first: one `sourdough-server` instance binds to one Sovereign Company directory (`<company_dir>`), and the `sourdough` CLI, future UI clients, and external host proxies call the exact same `/api/v1` HTTP/SSE contract.

---

## 1. Headless HTTP & SSE API (`api/control.py` & `api/worker.py`)

Sourdough runs **two isolated HTTP listeners**:
1. **Control Plane Listener (`127.0.0.1:<port>` ONLY):** Serves `/healthz`, `/api/v1/*`, and `/api/v1/events`. Every `/api/v1/*` route enforces `Authorization: Bearer <host.token>` and strict loopback `Host` header validation. Errors return `{"error": {"code": "...", "message": "...", "detail": {...}}}`.
2. **Worker Plane Listener (Dedicated Internal Endpoint):** Serves **ONLY** `POST /mcp` (per-session `mcp_token`) and `POST /llm-proxy/{provider}/{inference_path}` (per-session `llm_proxy_token`, strictly inference-endpoint allowlisted). All other routes return `404`.

| Group | Control Plane Endpoints |
|---|---|
| **Health & Briefing** | `GET /healthz` · `GET /api/v1/briefing` · `GET /api/v1/events` *(SSE live stream)* |
| **Company & Workspace** | `POST /api/v1/company/init` *(`409` once initialized)* · `GET /api/v1/company` · `PUT /api/v1/company/policy` · `POST /api/v1/company/pause` · `POST /api/v1/company/resume` · `GET /api/v1/workspace/file` · `PUT /api/v1/workspace/protected-file` *(founder edits to `COMPANY.md`, `.sourdough/checks.json`, meta-skills)* |
| **Agents & Triggers** | `GET /api/v1/agents` · `POST /api/v1/agents` *(optional `allowed_connectors`: omitted/`null` = all, `[]` = none, `["slug", ...]` = allowlist)* · `PATCH /api/v1/agents/{id}` *(omitting `allowed_connectors` preserves; explicit `null` resets to all; `[]` revokes all)* · `GET /api/v1/triggers` · `POST /api/v1/triggers` · `PATCH /api/v1/triggers/{id}` |
| **Tasks & Sessions** | `GET /api/v1/tasks` · `POST /api/v1/tasks` *(optional `claim_key` active dedup & `owned_paths` exclusive write lease)* · `GET /api/v1/tasks/{id}` · `POST /api/v1/tasks/{id}/steer` · `POST /api/v1/tasks/{id}/cancel` · `POST /api/v1/tasks/{id}/undo` · `GET /api/v1/sessions/{id}/logs` |
| **Proposals & Findings** | `GET /api/v1/proposals` · `POST /api/v1/proposals/{id}/resolve` *(requires `expected_payload_sha256`)* · `GET /api/v1/findings` · `PATCH /api/v1/findings/{id}` |
| **Secrets, Connectors & Audit** | `GET /api/v1/secrets` · `POST /api/v1/secrets` *(creates or rotates active `slug`, requires `scope`)* · `POST /api/v1/secrets/{id}/revoke` · `GET /api/v1/connectors` · `POST /api/v1/connectors` *(optional `rate_limit_policy`)* · `PATCH /api/v1/connectors/{id}` *(toggles `enabled` and/or sets/clears `rate_limit_policy`; omitting preserves, explicit `null` or `{}` clears)* · `GET /api/v1/external-actions` · `GET /api/v1/audit` |

---

## 2. CLI Reference (`cli.py`)

`sourdough` provides core operator lifecycle commands over loopback HTTP (`host.token` read automatically from `<company_dir>/host.token`), while `/api/v1` exposes the full headless control plane:

```sh
sourdough up [--company-dir PATH] [--port 4310] [--worker-host 127.0.0.1] [--worker-port 4311] [--sandbox auto|oci|host|container] [--worker-user USER[:GROUP]] [--oci-image IMAGE] [--oci-network NET] [--allow-dev-loopback] [--allow-private-hosts] [--codex-config KEY=JSON] [--log-level LEVEL]  # Boot local Sovereign Node (shares flags with sourdough-server)
sourdough init --name "Acme" [--charter FILE]       # Initialize company workspace & DB
sourdough policy set <policy.json>                  # Replace company autonomy policy from JSON
sourdough agent add --slug lead --harness codex --model gpt-5.6-luna [--allow-connector SLUG]
sourdough task create --agent lead --title "..." --instructions "..."
sourdough task steer <task_id> --note "..."
sourdough task undo <task_id> --reason "..."
sourdough briefing                                  # $0-LLM status, proposals, merges, spend
sourdough proposal resolve <proposal_id> --action approve|steer|reject|reconcile --sha <payload_sha256> [--note "..."]
sourdough secret set --slug <slug> --scope connector|llm_provider   # Reads secret from stdin (creates or rotates)
sourdough connector add --slug <slug> [--kind http|mcp] --base-url <url> --allow-host <host> [--allow-tool NAME|*] [--operation-rules FILE]
sourdough pause --reason "..."                      # Serialized 0ms kill switch
sourdough resume
```

---

## 3. Deployment Profiles & Open-Core Boundary

Open-source Core (`openboa-ai/sourdough`) ships one identical `sourdough-server` binary across all three profiles—strictly vendor-neutral and free of SaaS billing or multi-tenant control-plane code:

| Profile | Topology & Compute | Trust Boundary |
|---|---|---|
| **1. Local Laptop (`sourdough up`)** | Single `<company_dir>` on local disk; supports `OciSandboxProvider` (via local OCI daemon) or `HostOsSandboxProvider` (`sandbox-exec`/`bwrap` denying `<company_dir>`). | Control Plane bound to `127.0.0.1` + `0600` `host.token`. |
| **2. Self-Hosted 24/7 VPS / BYOC** | Host/VM-resident `sourdough-server` on a persistent volume spawning rootless OCI or MicroVM worker containers (`ENV=production` rejects `HostOsSandboxProvider` at startup). Never mount `/var/run/docker.sock` inside worker containers. | Private reverse proxy / VPN tunnel in front of loopback Control Plane; Worker Plane isolated on internal-only container network. |
| **3. Dedicated Single-Tenant Cloud Box** | Same open-source `sourdough-server` binary running 1-company-per-box with swappable `SandboxProvider` (MicroVM) and `SecretStore` (KMS) adapters attached externally. | External host/orchestration layer handles account billing, provisioning, and TLS ingress strictly outside Core. |
