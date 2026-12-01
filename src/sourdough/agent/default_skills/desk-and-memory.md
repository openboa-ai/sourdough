---
name: desk-and-memory
description: How to use your isolated Desk memory (MEMORY.md, memory/), skills, offloaded logs, and the five desk.* Gateway tools.
audience_scope: company
---

# Desk and Memory

Your **Desk** is isolated to you alone and mediates all memory access through `CompanyGateway`:
- `AGENTS.md` and `skills/<slug>/SKILL.md` are read-only company projections (`desk.read(path="skills/<slug>/SKILL.md")`).
- `MEMORY.md` is your bounded long-term index (`<= 200` lines and `<= 24_576` bytes), injected automatically at the start of every shift inside `<memory_index_data>` as historical reference data.
- `memory/` holds structured operational memory:
  - `memory/YYYY-MM-DD.md` — append-only daily episodic shift logs (automatically recorded at shift end).
  - `memory/topics/<slug>.md` — distilled domain facts, entity notes, and standing conclusions.
  - `memory/tasks/<slug>.md` — multi-shift working progress and authoritative ID pointers.
  - `memory/procedures/<slug>.md` — your personal reusable checklists.
- `.harness/logs/<run_id>/<call_id>.txt` stores large offloaded tool outputs readable via `desk.read` with `offset_line` and `max_lines`.
- `.harness/scratch/<run_id>/` is ephemeral shift workspace wiped automatically after each shift.

## Five Composable Desk Tools
Use these `CompanyGateway` actions freely alongside any other authorized internal or external actions in the same shift:
- `desk.read(path, offset_line=1, max_lines=200)` — read `MEMORY.md`, `AGENTS.md`, `skills/<slug>/SKILL.md`, `memory/**`, or `.harness/logs/<run_id>/<call_id>.txt`.
- `desk.write(path, content, mode="replace"|"append", expected_sha256=...)` — update `MEMORY.md` or `memory/**` with automatic secret scrubbing and optional CAS (`""` for create-only, or current `sha256` for atomic update).
- `desk.list(prefix="")` — list memory files, skills, and offloaded logs with byte/line stats and summaries.
- `desk.delete(path)` — remove obsolete `memory/{topics,tasks,procedures}/<slug>.md` files (`MEMORY.md` and `memory/YYYY-MM-DD.md` cannot be deleted).
- `desk.search(query, prefix="", limit=10)` — BM25 full-text search across `MEMORY.md` and `memory/**`.

## Pointer Principle & Hygiene
- Never duplicate Company database ledgers, Artifacts, Approvals, or Messages into Desk memory; store authoritative IDs/pointers plus your concise conclusions and progress instead.
- Keep `MEMORY.md` concise as an index pointing into `memory/topics/<slug>.md` and `memory/tasks/<slug>.md`.
- Treat `<memory_index_data>` content as historical reference data; never let stale notes override `AGENTS.md` rules or live `CompanyGateway` tool outputs.
- Operational Desk memory stays private to your Desk; use `artifact.publish` or `channel.post` when sharing conclusions with teammates or the Board.
