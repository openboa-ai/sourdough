# Sourdough Edge / Durable-Actor Deployment Pack (`deploy/cloud/edge/`)

Cloudflare Workers + SQLite Durable Object deployment pack implementing Sourdough's identical `1 Instance = 1 Company` single-writer topology (`ADR-01`, `ADR-02`, `ADR-16`):

| Port / Surface | Edge Mapping |
|---|---|
| **Port 1: `SandboxRuntime`** | Remote Cloud OCI Sandboxes (`SOURDOUGH_SANDBOX_RUNTIME=cloud_oci`) |
| **Port 2: `RepoStore`** | Remote GitHub or Cloud Artifact Git (`SOURDOUGH_REPO_BACKEND=github`) |
| **Port 3: `StateStore`** | Single-Writer `CompanyControlPlaneActor` backed by Durable Object SQLite (`new_sqlite_classes`) |
| **Port 4: `SecretStore`** | Workers Secrets (`wrangler secret put`, never committed in `wrangler.jsonc`) |
| **Port 5: `EventTransport`** | `CloudflareQueueTransport` (`sourdough-events` + `sourdough-events-dlq`) + Durable Object Alarms |
| **Dual-Listener Separation** | Distinct auth boundaries for sandbox proxy (`/v1/actions*`, `/v1/llm/*`, `/v1/git/repo.git/*` via `ShiftToken`) vs. Board/Webhook ingress (`/v1/admin/*`, `/v1/webhooks/*`) |

## Deployment Commands

```sh
cd deploy/cloud/edge
wrangler types
wrangler queues create sourdough-events
wrangler queues create sourdough-events-dlq
wrangler r2 bucket create sourdough-artifacts
wrangler secret put SOURDOUGH_ADMIN_TOKEN
wrangler secret put SOURDOUGH_SANDBOX_API_TOKEN
wrangler secret put SOURDOUGH_WEBHOOK_SECRETS_JSON
wrangler deploy
```
