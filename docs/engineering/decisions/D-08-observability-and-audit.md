# D-08: Dual-Plane Observability (OTLP + Immutable SQL `audit_log`) & Mandatory Scrubbing

- **Status:** Active
- **Owning Page:** [Audit & Telemetry](../../security/audit-and-telemetry.md)

## Context & Forces
High-frequency LLM/proxy telemetry and lossless governance audit records have opposite durability and volume profiles, and both sit directly in the blast radius of accidental credential leaks.

## Chosen Boundary
1. **Operational Telemetry via OpenTelemetry + `structlog`:** Direct OTel API/SDK (`gen_ai.*` Semantic Conventions, W3C `traceparent`) with zero-infra JSONL local fallback and prompt content capture `OFF` by default—never writing spans to Core SQL tables.
2. **Immutable Security Audit in Core DB (`audit_log`):** Strictly append-only SQL table committing governance mutations inside the same `UnitOfWork` and persisting boundary denials synchronously with the active W3C `trace_id`.
3. **Front-Door Scrubbing (`foundation/scrubbing.py`):** Mandatory redaction processor ahead of all logging, telemetry, JSONL transcripts, `audit_log`, and Git `pre-receive` serialization paths.

## Rejected Alternatives
- **Writing All Traces and Read Queries Into SQLite:** Causes write-lock contention and database bloat.
- **Relying Solely on Best-Effort External APM for Security Audits:** Loses accountability when external collectors are offline or sampled.
- **Custom Observability Port Abstraction Over OpenTelemetry:** Adds shallow wrapper boilerplate over an existing open standard.

## Accepted Trade-Offs
- Operators wanting centralized multi-instance dashboards connect an external OTLP collector rather than querying Sourdough's local SQLite for trace spans.

## Reconsideration Trigger
Regulatory requirement for external WORM/tamper-evident cryptographic log chaining beyond append-only SQL audit logs.
