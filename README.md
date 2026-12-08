# Sourdough

put the dough to work

Sourdough is an industry-neutral autonomous operating system for AI-staffed organizations. It separates a headless single-writer Control Plane—owning institutional identity, corporate charter, dynamic authorization, event-driven shift orchestration, work-centric collaboration, single-repository Git custody, double-entry accounting, and idempotent external connectors—from kernel-isolated employee sandboxes and optional human Board supervision clients.

## Five-Minute Quickstart

```sh
# 1. Build the Plane 2 agent sandbox image referenced by deploy/docker-compose.yml
docker build -f deploy/agent-sandbox.Dockerfile -t sourdough-agent:dev .

# 2. Start Control Plane (:8080 admin, :8000 internal sandbox proxy)
docker compose -f deploy/docker-compose.yml up -d

# 3. Check liveness and bootstrap the founding company (uses bundled template; pass --charter <path> to customize)
#    Run via the control-plane container, or install the host CLI with `pip install .` to invoke `sourdough` directly.
docker compose -f deploy/docker-compose.yml exec control-plane sourdough health
docker compose -f deploy/docker-compose.yml exec control-plane sourdough init

# 4. Inspect company status or open the optional Board Client at :8080
docker compose -f deploy/docker-compose.yml exec control-plane sourdough status
```

See [Deployment & Runbooks](docs/security/deployment-and-runbooks.md) for local Python, Kubernetes, PostgreSQL, and NATS setups.

## Documentation Wiki

Sourdough's documentation is organized as an evergreen product, platform, and engineering wiki describing the live system as a single cohesive whole:

| Section | What You Will Find |
|---|---|
| **[Wiki Home](docs/README.md)** | Role-based reading paths for Board operators, company builders, core engineers, and connector authors. |
| **[Product](docs/product/overview.md)** | Mission, Company Factory operating model, organizational roles, and canonical vocabulary. |
| **[Capabilities](docs/capabilities/missions-and-validation.md)** | Company Readiness, Missions & Validation, Effectiveness & Signals, Workstreams & Routines, and Corporate Economics. |
| **[Platform](docs/platform/architecture.md)** | Three-Plane architecture, Agent Harness, Action Gateway & `sd` CLI, 3-SSOT custody, and Board Client / Desktop host. |
| **[Configure & Extend](docs/extend/connectors.md)** | `CHARTER.md` & desks, external connectors (GitHub, MCP, HTTP/Webhook), app views, and model providers. |
| **[Security & Operations](docs/security/trust-and-isolation.md)** | Trust boundaries, dynamic policy engine, audit & OTLP telemetry, deployment, and incident runbooks. |
| **[Reference](docs/reference/control-plane-api.md)** | `:8000` / `:8080` HTTP routes, CLI & 28 built-in actions, 19 core tables, and `RuntimeConfig` schema. |
| **[Engineering](docs/engineering/package-topology.md)** | 3-tier DIP package topology, standards, testing & black-box evals, active architecture decisions, and proposed RFCs. |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [Engineering Contributing Guide](docs/engineering/contributing.md) for branch conventions, spec-first RFC workflow, and CI gates.
