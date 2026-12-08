# App Views & Widgets

**Purpose:** Render live external operational data and custom company dashboards in `:8080` Admin API, the optional Board Client, and authorized employee reads (`connector.view`)—without storing external vertical tables in Core DB or exhausting third-party rate limits.

---

## 1. Six Neutral Block Layouts (`foundation/contracts/connector.py`)

Every read-through view (`GET /v1/connectors/{name}/views/{view_id}` and agent action `connector.view`) declares one of six canonical `ViewLayout` values validated in `company/connectors/view_cache.py`:

| Layout | Canonical Payload Shape | Typical Use |
|---|---|---|
| **`metrics`** | `{"items": [{"label": str, "value": str \| int, "unit"?: str, "delta"?: str}]}` | KPI cards and headline status counters |
| **`table`** | `{"columns": [{"key": str, "label": str}], "rows": [dict]}` | Tabular inventories, PR lists, invoices, open issues |
| **`series`** | `{"x_label": str, "series": [{"name": str, "points": [[x, y]]}]}` | Time-series and trend charts |
| **`json`** | Any bounded JSON object | Diagnostic payloads and structured drill-downs |
| **`markdown`** | `{"markdown": str}` (or `{"content": str}`) | Narrative summaries and periodic reports |
| **`progress`** | `{"value" \| "percent": number, "max"?: number}` or `{"steps": [...]}` | Milestone or quota completion meters |

---

## 2. Plane 1 Bounded LRU+TTL Cache (`stale-while-error`)

Because each Single-Writer Control Plane serves one company, `BoundedViewCache` (`company/connectors/view_cache.py`) caches view payloads in Plane 1 memory without requiring Redis or external cache tiers:

- **Bounds:** `max_entries = 128`, `default_ttl_seconds = 30`, `max_ttl_seconds = 300`, rate-limited `?refresh=true` bypass.
- **Freshness Envelope:** Every response returns `{"view_id", "layout", "data", "cached_at_ns", "stale": bool, "error_hint"?: str}`.
- **Stale-While-Error Fallback:** If an upstream refresh times out or fails while a prior cached snapshot exists, Plane 1 serves the cached snapshot with `stale: true` and `error_hint`. On cold-cache upstream failure, Plane 1 returns RFC 9457 `502 Bad Gateway` / `504 Gateway Timeout` without swallowing `PolicyDeniedError`, `NotFoundError`, or `ValidationFailedError`.

---

## 3. Plane 1 `AppViewRegistry` (`/repo/company/widgets/*.json`)

Companies can commit declarative multi-block views under `/repo/company/widgets/*.json` on their configured repository default branch (`cfg.repo.default_branch`). Discovery, schema validation, IAM authorization, bounded repo reads, and allowlisted core metrics run strictly on **Plane 1** inside `src/sourdough/company/connectors/app_views.py`:

- **Manifest Validation:** Validates `version`, `id`, `title`, `description`, `refresh_seconds` (clamped strictly to `5..3600`), and `blocks`. Malformed or oversized (`> 256 KiB`) manifests return graceful `parse_error` entries without failing discovery.
- **Strictly Three Allowed Block Sources:**
  1. **`connector_view`:** Enforces `PolicyService` (`connector.view` on `connector:<name>`) for non-Board actors before dispatching through `BoundedViewCache` and `ConnectorService.fetch_view()`.
  2. **`repo_file`:** Bounded read (`<= 256 KiB`) from `cfg.repo.default_branch` rejecting path traversal and null bytes; supports `markdown` and JSON (auto-wrapping top-level JSON arrays as `{"items": parsed}`).
  3. **`core_metric`:** Strictly allowlisted to `{"scorecard", "budget_status", "work_summary", "readiness_summary"}` (unallowlisted metrics fail closed).
- **Unified Surfaces:** Served on `:8080` Admin API (`GET /v1/admin/views` and `GET /v1/admin/views/{view_id}/render?refresh=true`) for the Board Client (`CompanyWidgetView.tsx`) and exposed to authorized employees via built-in read-only actions **`view.list`** and **`view.render`**.
