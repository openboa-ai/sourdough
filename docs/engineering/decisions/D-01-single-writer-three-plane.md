# D-01: Single-Writer Three-Plane Control Plane & Immutable OCI Packaging

- **Status:** Active
- **Owning Page:** [Platform Architecture](../../platform/architecture.md)

## Context & Forces
Autonomous companies must enforce authorization, emergency pauses, double-entry accounting, inbox leases, and `ShiftToken` revocation consistently across laptops, single servers, and Kubernetes clusters—while isolating untrusted employee execution from host credentials and sibling company instances.

## Chosen Boundary
1. **Three Planes Everywhere:** Plane 1 (`Control Plane`, `1 Instance = 1 Company`, single-writer ACID process), Plane 2 (`Execution Plane`, kernel-isolated `SandboxRuntime` with default-deny egress strictly to Plane 1 `:8000`), and Plane 3 (`Repository Plane`, single Git repo).
2. **Immutable OCI Images + Externalized Binding:** Identical `deploy/control-plane.Dockerfile` and `deploy/agent-sandbox.Dockerfile` images across every environment, binding `SOURDOUGH_DATA_DIR`, `config.json`, `SecretStore` scope, and `instance_id` strictly at deploy time with zero ambient host paths.
3. **Fail-Closed Isolation:** Plane 1 never runs untrusted employee code in-process and never mounts raw `/var/run/docker.sock` directly (uses restricted `socket_proxy_url`).

## Rejected Alternatives
- **Split-Worker Control Plane Microservices:** Introduces distributed saga races between policy checks, `Operational Pause`, `ShiftToken` revocation, and transactional outbox admission for a single-company workload.
- **Host-Userspace Confinement / Direct Host Execution:** Prompt-injected scripts or compromised dependencies can read host secrets, sibling repos, or bypass egress filters.
- **Application Environment Enums (`dev` / `prod`):** Causes behavioral drift between local testing and production clusters.

## Accepted Trade-Offs
- Single-company horizontal write scaling is bounded by one Control Plane writer (`SQLite WAL` or `PostgreSQL`).
- Local development requires an OCI runtime or restricted sandbox runtime for full Plane 2 containment.

## Reconsideration Trigger
Multi-active geo-replicated Control Planes serving one company concurrently with proven write-throughput saturation beyond a single PostgreSQL writer.
