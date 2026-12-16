# Sourdough Harbor Adapter

Thin Harbor `BaseAgent` integration for running a genuine Sourdough Sovereign Company OS
inside any Harbor benchmark container without coupling Sourdough Core (`src/sourdough/`)
to Harbor.

## Architecture

- **`adapters/harbor/sourdough_harbor.py`** (Python 3.12+ Harbor plugin, zero `sourdough.*`
  imports): Subclasses Harbor's `Codex` agent to reuse container installation, auth staging,
  native TOML serialization, and benchmark MCP server forwarding, keeping credentials strictly
  in memory behind an authenticated loopback container bridge (`POST /exec`, `/upload_text`,
  `/upload_toml`, `/download_text`).
- **`scripts/harbor_company_runner.py`** (Python 3.14 Sourdough Company OS runner): Boots a
  real Sourdough Company (`CompanyService`, `MergeGate`, `Scheduler`, `McpToolServer`,
  SQLite WAL, bare `workspace.git`, and Worker Plane `/mcp`) with a `builder` agent and a
  clean-room `reviewer` agent.

## Usage

```bash
PYTHONPATH=/path/to/sourdough/adapters/harbor \
  harbor run -c path/to/suite.yaml \
  -a sourdough_harbor:SourdoughHarborAgent \
  -m openai/gpt-5.6-luna \
  --ak version=0.144.5 \
  --ak reasoning_effort=low \
  --ak max_review_rounds=2
```

Environment variables:

- `SOURDOUGH_PYTHON`: Optional path to Sourdough's Python 3.14 interpreter (defaults to
  `<repo>/.venv/bin/python`).
- `SOURDOUGH_HARBOR_WORKER_HOST`: Hostname containers use to reach Sourdough's Worker Plane
  `/mcp` listener (defaults to `host.docker.internal`).
- `SOURDOUGH_HARBOR_BIND_HOST`: Local interface for Sourdough's Worker Plane listener
  (defaults to `0.0.0.0`; set `127.0.0.1` on macOS Docker runtimes that route
  `host.docker.internal` to host loopback for tighter host exposure).
- `SOURDOUGH_HARBOR_MAX_WALL_SECONDS`: Optional overall trial wall-clock ceiling in seconds
  (defaults to `1500`).
