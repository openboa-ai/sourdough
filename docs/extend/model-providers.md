# Model Providers & LLM Proxy

**Purpose:** Route all employee model traffic through Plane 1 so Plane 2 sandboxes hold zero API keys or OAuth refresh tokens, token usage and USD costs are metered authoritatively, and provider endpoints remain cleanly swappable.

---

## 1. Proxy Custody Boundary (`:8000 /v1/llm/{provider}/*`)

Inside Plane 2, ACP harnesses (`codex`, `claude`, `gemini`) are configured with base URLs pointing strictly to Plane 1's `:8000 /v1/llm/{provider}/*` endpoint and carry only the short-lived `Bearer ShiftToken`:

1. **Admission:** Verifies `ShiftToken`, `Operational Pause`, shift `fencing_token`, per-shift turn limit, and `CompanyBudgetGuard.check_turn()` before forwarding any request upstream.
2. **Credential Injection (`runtime/proxy/llm_auth.py`, `llm_refreshers.py`):** Resolves the employee's `ExecutionProfile.secret_ref` from Plane 1 `SecretStore` (supporting static API keys and OAuth 2.1 tokens with single-flight refresh lock and circuit breaker) and injects upstream auth headers strictly outside Plane 2.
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

## 3. BYOK & External LLM Gateways

Because `llm.providers` supports configurable base URLs and OpenAI/Anthropic wire codecs, operators can either point directly at first-party provider APIs (BYOK) or point a `ProviderEndpoint` at an external self-hosted/managed LLM gateway (such as LiteLLM, OpenRouter, or cloud enterprise gateways) while keeping Plane 1's `ShiftToken`, `Operational Pause`, `BudgetGuard`, and `usage_records` custody shell unchanged.

---

## Target Evolution (Proposed RFCs)

- Consolidating shared OAuth token envelope & single-flight refresher in `foundation/oauth.py` and eliminating hot-path disk/SQL overhead in `BudgetGuard`: **[RFC 01](../engineering/rfcs/01-core-hardening-and-clean-naming.md)**.
- **Shift-Sticky Cache-Aware Model Routing** in `dispatcher.py` (selecting model tier at shift start rather than mid-shift inside `llm.py` to preserve >95% prompt KV-cache hit rate and avoid `2x+` cache-busting penalties, logging `router_reason` on `usage_records`): **[RFC 04](../engineering/rfcs/04-validation-governance-readiness-and-signals.md)**.
