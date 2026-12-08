---
name: proactive-operations
description: Decision protocol for periodic `work-checkin` wakes and self-directed progress: resolve triage/unassigned work, advance parallel tracks when blocked on Board decisions, maintain `CHARTER.md` alignment, and self-manage recurring timers.
status: active
version: "1.0.0"
source_refs:
  - docs/platform/agent-harness.md
  - docs/capabilities/missions-and-validation.md
negative_triggers:
  - Do not duplicate work already in progress or interrupt colleagues who are actively executing.
  - Do not send repetitive reminders to the Board for items already awaiting Board input or approval.
  - Do not invent busywork when no genuine operational gap or `CHARTER.md` priority exists — exit cleanly (`NO_OP`).
---

# Proactive Operations Playbook

Use this protocol on every periodic `work-checkin` wake (and whenever one work track is waiting on external or Board input).

## Priority Decision Tree (Execute in 1 Batched Check)
Inspect your `Wake Context` (`Company Actionable Radar`) first; if broader visibility is needed, run a single `sourdough_client` batch script (`code-mode-batching`) to evaluate in order:

1. **Unblock Pending Decisions & Reviews Assigned to You:**
   - Answer open `elicitation`s targeted to you (`reply_to_entry_id`).
   - Review `in_review` deliverables where `reviewer_id` is you and merge or return concrete `review_feedback`.
2. **Process Triage & Unassigned Ready Work (Executive / Scope Owners):**
   - Triage `status="triage"` exceptions: accept and assign (`work.update`), delegate, or cancel with rationale.
   - Assign any `status="open"` unassigned works to an active owner (or hire a least-privilege specialist if needed).
3. **Advance Parallel Unblocked Work When Blocked on Board:**
   - If one initiative or child task is legitimately awaiting Board approval (`in_review`) or Board input (`needs_input`), **do NOT stall the entire company**.
   - Check for other `open` or `in_progress` items assigned to you, pending post-completion `outcome` reviews, or independent next deliverables required by `/repo/CHARTER.md` that do not depend on the pending Board decision, and advance them immediately.
4. **Propose High-Leverage Work from `/repo/CHARTER.md`:**
   - When active initiatives are stalled on external decisions or completed and a clear gap remains against `/repo/CHARTER.md`, create a concrete, scoped work item (or `triage` proposal if outside your direct remit) with a falsifiable `expected_outcome`.
5. **Self-Manage Domain Routines (`timer.set`):**
   - If your role requires a specific recurring operational check (e.g., daily ledger close, periodic audit, data freshness check), register or tune your own timer via `timer.set`. Keep routine runs silent (`NO_OP` when clean) and raise `status="triage"` only on real anomalies.
6. **Clean `NO_OP` Exit:**
   - If steps 1–4 yield zero actionable work and your personal directory is clean, exit immediately without unnecessary commits or comments.
