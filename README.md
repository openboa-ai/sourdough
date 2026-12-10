# Sourdough

put the dough to work

Sourdough is an industry-neutral autonomous operating system for AI-staffed organizations. It separates a headless single-writer Control Plane—owning institutional identity, corporate charter, dynamic authorization, event-driven shift orchestration, work-centric collaboration, single-repository Git custody, double-entry accounting, and idempotent external connectors—from kernel-isolated employee sandboxes and optional human Board supervision clients.

## Five-Minute Quickstart

```sh
# 1. Build the Plane 2 agent sandbox image referenced by deploy/docker-compose.yml
docker build -f deploy/agent-sandbox.Dockerfile -t sourdough-agent:dev .

# 2. Start Control Plane (:8080 admin forwarded to 127.0.0.1:8080, :8000 internal sandbox proxy)
docker compose -f deploy/docker-compose.yml up -d

# 3. Check liveness and bootstrap the founding company (pass --charter <path> to customize)
#    Inside the container, admin_ingress binds to http://control-plane-admin:8080 and templates live in /opt/templates/founding.
#    (Alternatively, install the host CLI via `pip install .` and run `sourdough health`, `sourdough init`, `sourdough status` against 127.0.0.1:8080.)
docker compose -f deploy/docker-compose.yml exec control-plane sourdough --admin-url http://control-plane-admin:8080 health
docker compose -f deploy/docker-compose.yml exec control-plane sourdough --admin-url http://control-plane-admin:8080 init --template /opt/templates/founding

# 4. Inspect company status or open the optional Board Client at http://127.0.0.1:8080
docker compose -f deploy/docker-compose.yml exec control-plane sourdough --admin-url http://control-plane-admin:8080 status
```

See [Deployment & Runbooks](docs/security/deployment-and-runbooks.md) for local Python, Kubernetes, PostgreSQL, and NATS setups.

## Documentation Wiki

Every specification and implementation follows one strict governing order: **[TASTE.md](TASTE.md)** (operating mental model) → **[WHITEPAPER.md](WHITEPAPER.md)** (purpose, five core principles, and non-goals) → **[PRINCIPLES.md](PRINCIPLES.md)** (universal system & software design principles) → **[AGENTS.md](AGENTS.md)** (navigation and directory-scoped language contracts in [`src/AGENTS.md`](src/AGENTS.md) and [`apps/client/AGENTS.md`](apps/client/AGENTS.md)).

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
