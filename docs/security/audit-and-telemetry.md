# Audit & Telemetry

**Purpose:** Separate lossless, locally queryable security accountability from high-frequency operational debugging traces—while guaranteeing zero credential leakage and zero unapproved external exposure of internal company names.

---

## 1. Dual-Plane Observability Model

| Plane | Store / Transport | Contents | Retention & Invariants |
|---|---|---|---|
| **Security Audit (`audit_log`)** | Core DB (`StateStore`, SQLite/PostgreSQL) | All governance mutations (`policy.*`, `agent.*`, `config.patch`, `pause`, `connector.*`, `company.publish`, `ledger.post`) and **every** boundary denial. | Strictly append-only (`AuditStore` exposes zero `UPDATE`/`DELETE` methods). Mutations commit inside the **same `UnitOfWork`** as the state change; denials persist synchronously before returning. Carries active W3C `trace_id`. |
| **Operational Telemetry** | OpenTelemetry API/SDK (`foundation/telemetry.py`) + `structlog` JSONL | Distributed traces (`gen_ai.*` Semantic Conventions, W3C `traceparent` propagation), shift/proxy metrics, and structured logs binding `(instance_id, agent_id, shift_id, outbox_id, trace_id, span_id)`. | Never writes raw spans or read-only queries into Core SQL tables. Works with zero external infrastructure via local JSONL fallback, or exports via OTLP when configured. |

---

## 2. Privacy & Secret Hygiene Guarantees

1. **Prompt Content Capture Defaults `OFF`:** `gen_ai.input.messages`, `gen_ai.output.messages`, and `gen_ai.system_instructions` are never emitted unless explicitly opted in by the operator.
2. **Mandatory Front-Door Scrubbing (`foundation/scrubbing.py`):** Every structured log processor, OTLP attribute serializer, `AgentStateDir` JSONL writer, and `audit_log` writer passes through `scrub_value()` so API keys, bearer tokens, `ShiftToken`s, and authorization headers can never be serialized in plaintext.
3. **Zero External Leakage of Internal Names:** Sourdough is self-hosted by the owning company. Internal skill names, work titles, agent missions, and connector configurations never leave the company's own Plane 1 database or the operator's explicitly configured OTLP collector.
4. **Raw Shift Transcripts (`AgentStateDir`):** Complete scrubbed NDJSON shift transcripts live strictly on Plane 1 (`<data_dir>/state/agents/<id>/`) and are inspectable by the Board via `GET /v1/admin/shifts/{shift_id}/transcript`.
