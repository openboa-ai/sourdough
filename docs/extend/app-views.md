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

## 3. Declarative Company Widgets (`/repo/company/widgets/*.json`)

Companies can commit declarative multi-block dashboards under `/repo/company/widgets/*.json` combining connector views and repository files using the same six neutral layouts.

- **Current Baseline:** Parsed in the Board Client (`apps/client/src/connectors/repoWidgets.ts`).
- **Target Evolution:** Moving widget discovery, validation, IAM enforcement, `default_branch` reading, and caching into a server-side Plane 1 **`AppViewRegistry`** (and deleting frontend parsing) is specified in **[RFC 02](../engineering/rfcs/02-composable-connectors-and-delivery-budget.md)**.
