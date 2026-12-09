# Schema & Configuration Reference

This page is the single authoritative reference for Sourdough's **22 Core Database Tables** (`CORE_METADATA`), **3 Transport-Private Tables**, and **`RuntimeConfig` (`config.json`)**.

---

## 1. Core Database Tables (22 Tables in `CORE_METADATA`)

Defined via SQLAlchemy 2.0 Core in `src/sourdough/foundation/storage/` and migrated via Alembic (`0001`..`0012`):

| Bounded Context | Schema Module | Tables (22 Total) |
|---|---|---|
| **Org & Identity** | `schema.py` | `agents` |
| **Dynamic IAM & Approvals** | `schema.py` | `policies`, `policy_statements` *(`effect IN ('allow', 'deny', 'require_approval')`)*, `policy_bindings`, `approval_requests` |
| **Scheduling & Execution** | `schema.py` | `event_subscriptions`, `timers`, `inbox`, `shifts` |
| **Work & Collaboration** | `schema.py`, `schema_work.py` | `work_items` *(includes `validation_spec_json`, `validation_status`, `budget_usd_minor`, `budget_tokens`, `budget_max_shifts`)*, `work_entries`, `work_relations` |
| **External Connectors** | `schema.py` | `connectors` *(includes `ledger_authority IN ('none', 'simulated', 'authoritative')` and `target_binding_json`)*, `connector_outbox` |
| **Artifacts & Spills** | `schema.py` | `artifacts` *(content-addressed `0o600` blobs under `<data_dir>/artifacts/<sha256[:2]>/<sha256>`)* |
| **Audit, Signals & Board State** | `schema.py` | `audit_log`, `board_state`, `operational_signals` *(partial unique index `uq_operational_signals_active_dedupe` on active `dedupe_key WHERE status != 'resolved'`)* |
| **Ledger & AI Usage** | `schema_ledger.py` | `ledger_accounts`, `ledger_transactions`, `ledger_entries`, `usage_records` *(includes `router_reason`)* |

### Transport-Private Tables (3 Tables in `events.sqlite`)
Owned exclusively by `SqlEventTransport` (`foundation/storage/event_stream.py`, `transport_metadata`):
- `event_stream`, `event_consumer_offsets`, `event_outbox`.

---

## 2. `RuntimeConfig` (`<SOURDOUGH_DATA_DIR>/config.json`)

Validated strictly with Pydantic v2 (`extra="forbid"`) in `src/sourdough/foundation/config.py`. Mutations via `PATCH /v1/admin/config` enforce SHA-256 `base_hash` optimistic concurrency, RFC 7396 Merge Patch with explicit `replace_paths` for list/map replacements, and reject `__SOURDOUGH_REDACTED__` sentinel strings.

| Top-Level Section | Reload Mode | Owns |
|---|---|---|
| `instance_id` | `restart_required` | Unique instance scope for sandboxes, secrets, and logs |
| `company` | `live` | `name`, `admin_ids`, `executive_agent_id`, `max_parallel_agents`, `denied_actions`, `external_effect_policy` (`read`, `internal_write`, `external_commit`, `financial_commit`), `max_loop_depth`, `max_review_rounds` |
| `budgets` | `live` | `enabled`, company and default per-agent daily USD/token limits, and deprecated migration-only `agent_overrides` (runtime overrides persist in `agents.budget_override_json`) |
| `execution_profiles` | `live` | Named compute/model presets (`adapter`, `provider`, `model`, `reasoning_effort`, `auth_mode`, `secret_ref`, `billing_mode`, context rollover thresholds) |
| `events` | `restart_required` | Port 5 `EventTransport` backend (`sql`, `nats`) and consumer settings |
| `sandbox` | `restart_required` | Port 1 `SandboxRuntime` driver (`openshell`, `docker`), default image, `socket_proxy_url`, resource ceilings |
| `repo` | `restart_required` | Port 2 `RepoStore` backend (`local`, `github`, `generic`), `default_branch`, remote settings |
| `secrets` | `restart_required` | Port 4 `SecretStore` backend (`file`, `env`, `keychain`) and scope |
| `llm` | `live` | Upstream `providers` endpoints and declarative `rate_cards` |
| `sandbox_proxy` | `restart_required` | `:8000` `bind_host`/`bind_port`, `advertised_url` reachable from Plane 2, and `shift_token_ttl_seconds` (`live`) |
| `admin_ingress` | `restart_required` | `:8080` `bind_host` and `bind_port` |
