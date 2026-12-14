# Proposed RFCs

This directory holds **strictly active, unmerged architectural proposals** before they are implemented in code.

---

## 1. Mechanically Enforced Lifecycle Rules (`.github/scripts/check_docs.py`)

1. **Kebab-Case Naming:** Every RFC file under `docs/rfcs/` (other than `README.md`) MUST use lowercase kebab-case naming (`^[a-z0-9][a-z0-9-]*\.md$`, e.g., `sqlite-migrations.md`).
2. **Required Status Line:** Every RFC file under `docs/rfcs/` (other than `README.md`) MUST include the exact header line:
   ```markdown
   - **Status:** Proposed
   ```
3. **Mandatory Fold-and-Delete on Merge:** In the exact same PR where the implementation lands, fold the final verified contracts into the owning evergreen specification(s) under `docs/` and **delete the RFC file**. Never leave accepted, merged, or obsolete RFCs behind—Git history preserves evolution while `docs/` stays 100% evergreen truth.

---

## 2. When to Write an RFC & Required Review Sections

Draft a concise proposal whenever a change introduces or alters a durable commitment: persisted SQLite WAL schema, one of the Three Swappable Infrastructure Ports, public `/api/v1` or `/mcp` contracts, security trust boundaries, or Company OS state machines. Reviewers check for three sections:
- **Thesis & Premise Check:** Plain-prose statement of the problem, what simpler alternatives were evaluated and cut (`TASTE.md`), and which `WHITEPAPER.md` / `PRINCIPLES.md` laws apply.
- **Contract & Boundary Changes:** Exact data model, port, API, or security invariant delta.
- **Failure Modes & Independent Verification Plan:** How normal, denied, concurrent, and crash-recovery paths will be proven mechanically before merge.
