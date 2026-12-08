# Deployment & Runbooks

**Purpose:** Run identical, digest-pinned Sourdough instances across laptops, single-host servers, and Kubernetes clusters with zero ambient host state, safe multi-instance isolation, and deterministic crash recovery.

---

## 1. Local Quickstart (Docker Compose)

```sh
# 1. Build the Plane 2 agent sandbox image referenced by SOURDOUGH_SANDBOX_IMAGE
docker build -f deploy/agent-sandbox.Dockerfile -t sourdough-agent:dev .

# 2. Start Control Plane (:8080 admin forwarded to 127.0.0.1:8080, :8000 internal sandbox network) + restricted docker-proxy
docker compose -f deploy/docker-compose.yml up -d

# 3. Verify health & initialize founding company (pass --charter <path> to customize)
#    Inside the container, admin_ingress binds to http://control-plane-admin:8080 and templates live in /opt/templates/founding.
#    (With host CLI installed via `pip install .`, run `sourdough health`, `sourdough init`, `sourdough status` against 127.0.0.1:8080.)
docker compose -f deploy/docker-compose.yml exec control-plane sourdough --admin-url http://control-plane-admin:8080 health
docker compose -f deploy/docker-compose.yml exec control-plane sourdough --admin-url http://control-plane-admin:8080 init --template /opt/templates/founding

# 4. Inspect status & connect optional Board Client at http://127.0.0.1:8080
docker compose -f deploy/docker-compose.yml exec control-plane sourdough --admin-url http://control-plane-admin:8080 status
```

### Immutable OCI Packaging & Externalized Binding (`deploy/`)
- `deploy/control-plane.Dockerfile` and `deploy/agent-sandbox.Dockerfile` ship identical container images across every environment (no application-level `dev`/`prod` branches).
- **Zero Ambient Host State:** Bind `SOURDOUGH_DATA_DIR`, mounted `config.json`, `SecretStore` scope, single `repo` target, ingress port, and `instance_id` strictly at deploy time—enabling multiple isolated companies on one host with zero bleed.
- **Never Mount Raw `/var/run/docker.sock`:** `deploy/docker-compose.yml` isolates OCI daemon access behind a restricted `socket_proxy_url` (`http://docker-proxy:2375`).
- **Kubernetes & Scale Pack (`deploy/cloud/k8s/`):** Supports PostgreSQL (`StateStore`), NATS JetStream (`EventTransport`), and an optional Cloudflare edge reverse-proxy template (`deploy/cloud/edge/`).

---

## 2. Portable Template Export vs. Operational Backup

Distinguish two distinct operations cleanly:

| Operation | Mechanism | Included | Excluded |
|---|---|---|---|
| **Portable Company Template Export** | `sourdough export` (`POST /v1/admin/export`, `company/admin/bootstrap.py`) | Reusable company template (`team.yaml` policies/agents structure + `/repo` snapshot) | **Zero secrets**, zero runtime history, zero ledger/audit/transcript rows |
| **Operational Backup & Restore** | Stop Control Plane (or run online `sqlite3 .backup` / `pg_dump`) + snapshot `<data_dir>/repo.git` + `config.json` + `<data_dir>/state/` | Full durable institutional state (`company.sqlite` / PG dump, `repo.git`, `events.sqlite`, `config.json`, `state/pause_state.json`, `state/agents/`) so restores preserve active `Operational Pause` kill switches and Context VM `scope_state.json` | Ephemeral sandbox containers and transient `state/oauth_pkce/` verifiers; handle `secrets/` under separate KMS/encrypted backup controls |

---

## 3. Operational Runbooks

### Emergency Incident Pause
```sh
sourdough pause company:all --reason "Investigating external connector anomaly"
# Or narrow scope: sourdough pause connector:github  |  sourdough pause agent:finance
sourdough status
# After remediation:
sourdough resume company:all
```

### Control Plane Crash Recovery (`start == recover`)
No special disaster-recovery mode is needed. Restarting `sourdough-server` automatically:
1. Acquires the exclusive POSIX `WriterLease` on `<data_dir>`.
2. Runs Alembic migrations and initializes an empty `ShiftTokenRegistry` (invalidating all pre-crash tokens).
3. Executes `reclaim_expired_shifts()` (`fencing_token++`, re-queues retryable inbox items).
4. Runs `reconcile_instance(instance_id)` to clean up orphaned sandboxes belonging strictly to this `instance_id`.
5. Runs startup connector outbox reconciliation for orphaned `pending` / `outcome_unknown` records and starts the 15-second periodic background reconciler (`next_reconcile_at_ns` exponential backoff up to 12 attempts).

### Resolving Stuck Outbox Holds (`outcome_unknown`)
1. Inspect holds via `outbox.list` or Board Client (`System -> Apps & Outbox`).
2. Trigger adapter reconciliation: `POST /v1/admin/connectors/{name}/reconcile`.
3. If the external service does not support idempotent lookup, verify externally and manually resolve via `POST /v1/admin/outbox/{outbox_id}/resolve` (`succeeded` or `failed`, logged in `audit_log`).

### Dead-Letter Inbox Items
Inspect failed inbox items (`GET /v1/admin/inbox`) and either retry (`POST /v1/admin/inbox/{item_id}/retry`) after fixing the underlying cause or cancel (`POST /v1/admin/inbox/{item_id}/cancel`).
