# Model Providers & LLM Proxy

**Purpose:** Route all employee model traffic through Plane 1 so Plane 2 sandboxes hold zero API keys or OAuth refresh tokens, token usage and USD costs are metered authoritatively, and provider endpoints remain cleanly swappable.

---

## 1. Proxy Custody Boundary (`:8000 /v1/llm/{provider}/*`)

Inside Plane 2, ACP harnesses (`codex`, `claude`, `gemini`) are configured with base URLs pointing strictly to Plane 1's `:8000 /v1/llm/{provider}/*` endpoint and carry only the short-lived `Bearer ShiftToken`:

1. **Admission:** Verifies `ShiftToken`, `Operational Pause`, shift `fencing_token`, per-shift turn limit, and zero-I/O O(1) `CompanyBudgetGuard.check_turn()` (backed by `ConfigManager.current_config()` caching) before forwarding any request upstream.
2. **Credential Injection (`runtime/proxy/llm_auth.py`, `llm_refreshers.py`, `foundation/oauth.py`):** Resolves the employee's `ExecutionProfile.secret_ref` from Plane 1 `SecretStore` (supporting static API keys and OAuth 2.1 tokens via shared `OAuthTokenEnvelope` + `SingleFlightRefresher` lock and circuit breaker) and injects upstream auth headers strictly outside Plane 2.
3. **Usage & Cost Metering (`runtime/proxy/llm_codec.py`, `llm_usage.py`):** Parses streaming/non-streaming provider usage events, computes exact integer `cost_usd_minor` from `config.json` `llm.rate_cards`, tracks peak context ratio for Context VM rollover decisions, and settles `usage_records` at shift completion.

---

## 2. `ExecutionProfile` Configuration

Profiles live in `config.json` (`execution_profiles.<name>`, live-reloadable):

| Field | Role |
|---|---|
| `adapter` & `provider` | Harness adapter (`acp`) and provider identity (`openai_codex`, `anthropic_claude`, or `google_gemini`). Immutable on an existing employee (`retire` + `hire` to switch providers). Custom upstream gateway URLs are configured separately under `llm.providers`. |
| `model` & `reasoning_effort` | Target model identifier and reasoning level (`low`, `medium`, `high`) snapshotted onto every `Shift`. |
| `auth_mode` & `secret_ref` | `subscription_oauth` or `api_key`, referencing a key in `SecretStore` (never raw secrets in `config.json`). |
| `billing_mode` | `api_usage` (variable cost posted to ledger) vs. `subscription` (usage tracked without double-counting fixed subscription invoices). |
| `context_window_tokens` & `session_rollover_ratio` | Thresholds driving clean Context VM session rollovers. |

---

## 3. BYOK, External LLM Gateways & Shift-Sticky Model Routing

- **BYOK & External Gateways:** Because `llm.providers` supports configurable base URLs and OpenAI/Anthropic wire codecs, operators can point directly at first-party provider APIs (BYOK) or point a `ProviderEndpoint` at an external self-hosted or managed LLM gateway while keeping Plane 1's `ShiftToken`, `Operational Pause`, `BudgetGuard`, and `usage_records` custody shell unchanged.
- **Shift-Sticky Cache-Aware Model Routing (`company/dispatch/routing.py`):** `CompanyDispatcher` evaluates `select_shift_execution_profile(...)` **once** at shift start from `(agent profile, is_consolidation, work_kind, escalation_count)` while enforcing immutable `(adapter, provider)` compatibility—never switching models mid-shift inside `llm.py` so upstream prompt KV-cache hit rates stay high and avoid cache-busting penalties. Every settled shift logs its routing decision in `usage_records.router_reason`, surfaced in `company.scorecard`'s `router_and_cache` view.
