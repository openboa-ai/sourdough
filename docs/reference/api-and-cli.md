# Headless API, CLI & Deployment Profiles

Every capability in Sourdough is headless-first: one `sourdough-server` instance binds to one Sovereign Node directory (`<company_dir>`), and the `sourdough` CLI, future UI clients, and external host proxies call the exact same `/api/v1` HTTP/SSE contract.

---

## 1. Headless HTTP & SSE API (`api/control_app.py` & `api/worker_app.py`)

Sourdough runs **two isolated HTTP listeners**:
1. **Control Plane Listener (`127.0.0.1:<port>` ONLY):** Serves `/healthz`, `/api/v1/*`, and `/api/v1/events` (`sse-starlette` with `Last-Event-ID` catch-up). Every `/api/v1/*` route enforces `Authorization: Bearer <host.token>`, strict loopback `Host` header validation, and non-loopback CORS denial; `POST /api/v1/signals` additionally enforces raw-body HMAC-SHA256 verification with `±300s` replay protection and dual-secret rotation overlap whenever the target connector declares `webhook_secret_id`. Errors return `{"error": {"code": "...", "message": "...", "detail": {...}}}`.
2. **Worker Plane Listener (Dedicated Internal Endpoint):** Serves **ONLY** `POST /mcp` (per-`Run` `mcp_token`), `POST /llm-proxy/{provider}/{inference_path}` (per-`Run` `llm_proxy_token`, strictly inference-endpoint allowlisted), and authenticated `/git/{workspace_slug}.git/*`. All other routes return `404`.

| Group | Control Plane Endpoints |
|---|---|
| **Health & Briefing** | `GET /healthz` · `GET /api/v1/briefing` · `GET /api/v1/events` *(SSE live stream with `Last-Event-ID`)* |
| **Company & Workspaces** | `POST /api/v1/company/init` *(`409` once initialized; auto-seeds built-in `company` workspace)* · `GET /api/v1/company` · `PUT /api/v1/company/policy` · `POST /api/v1/company/pause` · `POST /api/v1/company/resume` · `GET /api/v1/workspaces` · `POST /api/v1/workspaces` *(attach `attached_git` repo)* · `PATCH /api/v1/workspaces/{workspace_id}` · `GET /api/v1/workspaces/{slug}/file` · `PUT /api/v1/workspaces/{slug}/protected-file` *(founder edits to `COMPANY.md`, `.sourdough/checks.json`, `memory/company/founder-decisions.md`)* |
| **Agents & Triggers** | `GET /api/v1/agents` · `POST /api/v1/agents` *(sets `mandate`, open `harness`, `harness_options`, `writable_paths` [`[]` deny-all, `<ws>:<glob>`, or `*:**`], `allowed_connectors`, `daily_budget_micros`, `max_concurrent_runs`)* · `PATCH /api/v1/agents/{agent_id}` · `GET /api/v1/triggers` · `POST /api/v1/triggers` *(`cron \| timer \| signal`)* · `PATCH /api/v1/triggers/{trigger_id}` |
| **Work, Runs & Changesets** | `GET /api/v1/work` · `POST /api/v1/work` *(supports `open` unclaimed board items, targeted `agent_id`, `workspace_id`, `partition_key`, `priority`, `available_at`, `claim_key`, `capabilities`, `depends_on`, `max_tree_cost_micros`)* · `GET /api/v1/work/{work_id}` · `POST /api/v1/work/{work_id}/steer` · `POST /api/v1/work/{work_id}/cancel` *(cascading)* · `GET /api/v1/runs/{run_id}/logs` · `GET /api/v1/changesets` · `POST /api/v1/changesets/{changeset_id}/undo` *(idempotent 1-click `[Undo]`)* |
| **Proposals & Findings** | `GET /api/v1/proposals` · `POST /api/v1/proposals/{proposal_id}/resolve` *(requires `expected_payload_sha256`; auto-mirrors non-empty `resolution_note` into `Company Memory`)* · `GET /api/v1/findings` · `PATCH /api/v1/findings/{finding_id}` |
| **External World, Secrets & Audit** | `GET /api/v1/secrets` · `POST /api/v1/secrets` *(creates or rotates active `slug`, requires `scope`)* · `POST /api/v1/secrets/{secret_id}/revoke` · `GET /api/v1/connectors` · `POST /api/v1/connectors` *(with `operation_rules`, optional `reconcile_rules`, `rate_limit_policy`, `pinned_tools_sha256`, `webhook_secret_id`)* · `PATCH /api/v1/connectors/{connector_id}` · `GET /api/v1/external-actions` · `POST /api/v1/signals` *(HMAC/replay-verified idempotent untrusted inbound `Signal` ingest + 4-step routing)* · `GET /api/v1/signals` · `GET /api/v1/audit` |

---

## 2. CLI Reference (`cli.py`)

`sourdough` provides core operator lifecycle commands over loopback HTTP (`host.token` read automatically from `<company_dir>/host.token`):

```sh
sourdough up [--company-dir PATH] [--port 4310] [--worker-host 127.0.0.1] [--worker-port 4311] [--sandbox auto|oci|host|container] [--worker-user USER[:GROUP]] [--oci-image IMAGE] [--oci-network NET] [--allow-dev-loopback] [--allow-private-hosts] [--log-level LEVEL]
sourdough init --name "Acme" [--charter FILE]
sourdough policy set <policy.json>
sourdough workspace attach --slug engine --path /path/to/repo [--branch main]
sourdough agent add --slug lead --mandate "Own core execution" --harness codex --model gpt-6-luna [--harness-option KEY=JSON] [--allow-connector SLUG] [--max-concurrent-runs 2]
sourdough work create [--agent lead] [--workspace engine] [--partition KEY] --title "..." --instructions "..."
sourdough work steer <work_id> --note "..."
sourdough work cancel <work_id> --reason "..."
sourdough changeset undo <changeset_id> --reason "..."
sourdough signal send --connector mail --event-id msg-1 --correlation-key thread-42 --payload FILE
sourdough briefing                                  # $0-LLM presence, proposals, changesets, findings, spend
sourdough proposal resolve <proposal_id> --action approve|steer|reject|reconcile --sha <payload_sha256> [--note "..."]
sourdough secret set --slug <slug> --scope connector|llm_provider
sourdough connector add --slug <slug> [--kind http|mcp] --base-url <url> --allow-host <host> [--allow-method GET|POST] [--allow-path /v1/**] [--allow-tool NAME|*] [--operation-rules FILE] [--reconcile-rules FILE]
sourdough pause --reason "..."                      # Serialized 0ms kill switch
sourdough resume
```

---

## 3. Deployment Profiles & Open-Core Boundary

Open-source Core (`openboa-ai/sourdough`) ships one identical `sourdough-server` binary across all three profiles—strictly vendor-neutral and free of SaaS billing or multi-tenant control-plane code:

| Profile | Topology & Compute | Trust Boundary |
|---|---|---|
| **1. Local Laptop (`sourdough up`)** | Single `<company_dir>` on local disk; supports `OciSandboxProvider` (via local OCI daemon) or `HostOsSandboxProvider` (`sandbox-exec`/`bwrap` denying `<company_dir>`). | Control Plane bound to `127.0.0.1` + `0600` `host.token`. |
| **2. Self-Hosted 24/7 VPS / BYOC** | Host/VM-resident `sourdough-server` on a persistent volume spawning rootless OCI or MicroVM worker sandboxes (`ENV=production` rejects `HostOsSandboxProvider` and `ContainerSandboxProvider` at startup). Never mount `/var/run/docker.sock` inside worker sandboxes. | Private reverse proxy / VPN tunnel in front of loopback Control Plane (forwarding authenticated external webhooks to `POST /api/v1/signals`); Worker Plane isolated on internal-only container network. |
| **3. Dedicated Single-Tenant Cloud Box** | Same open-source `sourdough-server` binary running 1-company-per-box with swappable `SandboxProvider` (MicroVM / remote sandboxes) and `SecretStore` (KMS) adapters attached externally. | External host/orchestration layer handles account billing, provisioning, and TLS ingress strictly outside Core. |
