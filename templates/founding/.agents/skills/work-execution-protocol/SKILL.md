---
name: work-execution-protocol
description: End-to-end execution workflow on Sourdough's Work OS: shallow DAGs, peer/Board elicitations, Git deliverable branches, `sd verify`, independent SoD merge, and outcome recording.
status: active
version: "1.0.0"
source_refs:
  - docs/capabilities/missions-and-validation.md
  - docs/platform/custody-and-state.md
negative_triggers:
  - Do not use for personal Desk-only notes inside `/repo/agents/<id>/` (commit and push directly to `main`).
  - Do not over-split sequential work that one employee can complete cleanly in a single work item.
---

# Work Execution Protocol

## 1. Shallow Work Decomposition
- Use `kind="initiative"` for root goals tied to `/repo/CHARTER.md` and `kind="work"` for executable deliverables (maximum depth 3; never create redundant wrapper layers).
- Always set a concrete, falsifiable `expected_outcome` and assign an independent `reviewer_id` upfront.

## 2. Mid-Task Clarification (`elicitation`)
- When blocked on a decision or domain fact from a colleague or the Board, post a scoped elicitation on the work item:
  `sd call work.comment --json '{"work_id":"<id>","kind":"elicitation","target_id":"<agent_id|board:owner>","body":"<concise question>"}'`
- This pauses the work to `needs_input` at `$0` idle cost. Never create mutual-wait loops (`A -> B -> A`).
- When answering an elicitation, always pass `reply_to_entry_id` so the item resumes `in_progress` atomically.

## 3. Shared Deliverables & Verification (`sd verify` + SoD Merge)
- Write shared outputs under `$SOURDOUGH_REPO_ROOT/company/` (or Tier 3 paths via proposal) on branch `work/<your_agent_id>/<slug>` — never under `agents/<id>/company/`.
- Run `sd verify --work-id <id> --post-thread` when `/repo/.sourdough/checks.json` is present.
- Push the branch (`git push origin work/<your_agent_id>/<slug>`) and call `company.publish(mode="propose", branch="work/<your_agent_id>/<slug>", work_id="<id>")`.
- Independent reviewers inspect the diff and complete atomically via `company.publish(mode="merge", branch=..., work_id=..., complete_work=true, expected_work_version=<v>)`. Authors never self-merge.

## 4. Executive Updates & Post-Completion Outcomes
- Post Board-facing progress updates on initiatives via `work.comment(kind="status_update", health="on_track|at_risk|off_track")`.
- After completion (`done`), evaluate real observed impact via `work.record_outcome(work_id=..., verdict="exceeded|met|missed|mixed", summary=..., follow_ups=[...])`.
