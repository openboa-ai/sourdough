# Consume the Control Plane API

Document Class: **Normative Feature Intent (v2)** · [Board Client](../README.md) · [Client Architecture](../architecture.md) · [System Specification (`SPEC.md §6.4, §7, ADR-07`)](../../SPEC.md) · [Development Lifecycle](../../engineering/lifecycle.md)

Primary Capability: [Establish Governance, Configuration & Inspection](../../capabilities.md#mandate).

---

## 1. Operational Objective
Authorized human governance principals and optional client interfaces MUST inspect company state, subscribe to live state transitions, manage non-secret `RuntimeConfig` safely (`config.get` / `config.patch`), converse 1:1 with the Founder/CEO, and submit explicitly confirmed governance commands without direct `StateStore` access, per-click CLI spawns, ambient host paths, or client-resident credentials.

## 2. Normative Outcome
- Plane 1 (`Control Plane`, `sourdough-server`) exposes a single-writer-guarded, versioned Control Plane API (`GET /v1/meta`, authorized read projections, `GET /v1/events` redacted NDJSON streaming, idempotent `POST /v1/commands` & `GET /v1/commands/{command_id}`, `config.get` / `config.patch`, and read-only `RepoStore` inspection) over authenticated HTTP/HTTPS or an instance-scoped local admin UDS (`<SOURDOUGH_DATA_DIR>/run/control.sock`).
- `ClientWebBridge` (`sourdough client-web`) bridges browser HTTP strictly on `127.0.0.1` with `Host`/`Origin`/`Sec-Fetch-Site` pinning, port-bound cookies, and `0o600` `O_NOFOLLOW` write-ahead outbox persistence.
- Domain projections and commands (`trading`) fail closed (`404`/`422`) when `"trading"` is absent from `active_domains`.
- Autonomous shift execution, trading reconciliation, and crash recovery MUST remain completely operational with the client and web bridge stopped (`ADR-07`).

## 3. Scoped Change Specifications
- [Transport, Loopback Bridge & Role Authorization](bridge-and-auth/spec.md)
- [Meta, `RuntimeConfig` Schema & Authorized Read Projections](projections/spec.md)
- [Event Stream, Runtime Wakeups & Typed Commands](commands-and-events/spec.md)
- [Three-Tier Trading Execution Boundary](paper-boundary/spec.md)
