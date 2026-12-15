# Sourdough Architecture & Specification Wiki

Welcome to the canonical evergreen specification for **Sourdough** (*put the dough to work*) — **AI Native Company OS**.

Every document here obeys one strict top-down governing order:
**[`TASTE.md`](../TASTE.md)** *(Operating Mental Model)* -> **[`WHITEPAPER.md`](../WHITEPAPER.md)** *(Purpose, Five Core Laws & Non-Goals)* -> **[`PRINCIPLES.md`](../PRINCIPLES.md)** *(Universal Design Principles)* -> **this Wiki & Executable Verification Gates**.

---

## Architectural Map

Sourdough owns strictly the **agent-native Company OS seam** and its **external structural containment boundaries**. Frontier agent harnesses (`codex`, `claude`, `gemini`), standard `git`, embedded SQLite 3.45+ WAL, and OCI containers do the heavy lifting underneath—swappable without touching company truth.

| Domain | Owning Layer | Authoritative Specification |
|---|---|---|
| **Architecture & Vocabulary** | `domain/` (L0) | [System Architecture](architecture/system.md) · [Glossary & Naming Canon](architecture/glossary.md) |
| **Storage & Git Workspace** | `platform/` (L1) | [Sovereign Node, SQLite WAL Schema & Git Workspace](platform/storage.md) |
| **Workers, Containment & MCP** | `platform/` · `company/` | [Native Harnesses, Containment, LLM Proxy & MCP Tools](runtime/workers-and-mcp.md) |
| **Security & Outbound Gateway** | `platform/` · `company/` | [Trust Boundaries, Secrets, Outbound Gateway & Policy](security/boundaries-and-gateway.md) |
| **Company OS** *(Unique 0->1)* | `company/` (L2) | [Operating Model, Merge Gate, Autonomy & Human Experience](company-os/operating-model.md) |
| **Interface & Verification** | `api/` (L3) · CI | [Headless API, CLI & Deployment Profiles](reference/api-and-cli.md) · [Verification, Measurement & Engineering Workflow](reference/verification.md) · [AI-Native SDLC](sdlc.md) |
| **Active RFCs** | Pre-merge only | [Proposed RFCs](rfcs/README.md) |

---

## Reading Paths

- **Founder / Operator:** [Whitepaper](../WHITEPAPER.md) -> [Operating Model](company-os/operating-model.md) -> [Security & Human Stops](security/boundaries-and-gateway.md) -> [API & CLI](reference/api-and-cli.md)
- **Core Engineer:** [System Architecture](architecture/system.md) -> [Glossary](architecture/glossary.md) -> [Storage & Git](platform/storage.md) -> [Workers & MCP](runtime/workers-and-mcp.md) -> [Verification](reference/verification.md)
- **Adapter / Host Engineer:** [Three Swappable Ports](architecture/system.md#4-open-core-boundary--three-swappable-infrastructure-ports) -> [Boundaries & Gateway](security/boundaries-and-gateway.md) -> [Deployment Profiles](reference/api-and-cli.md#3-deployment-profiles--open-core-boundary)
