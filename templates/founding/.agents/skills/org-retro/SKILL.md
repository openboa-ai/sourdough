---
name: org-retro
description: Quantitative retrospective protocol using company.scorecard to diagnose shift failures, no-op wake waste, review bottlenecks, post-merge outcome misses, and thrashing, then refine skills, schedules, or staffing.
status: active
version: "1.0.0"
source_refs:
  - docs/capabilities/effectiveness-and-signals.md
  - docs/capabilities/economics-and-budgets.md
negative_triggers:
  - Do not run a company-wide retrospective when fewer than 5 shifts or 1 completed work item occurred in the lookback window.
  - Do not blame or retire an employee based on a single transient upstream LLM or network timeout.
  - Do not adjust daily budgets without documenting a concrete work_id and root-cause rationale.
---

# Quantitative Organizational Retrospective

Use this playbook during periodic leadership reviews, after repeated `work.outcome_recorded` misses, or when operational efficiency degrades.

## 1. Inspect Objective Evidence First (`company.scorecard`)
Call `company.scorecard(window_days=7)` (or `agent_id="self"` for self-review):
- **Execution hygiene:** check `shift_success_rate`, `error_counts_by_code`, `noop_ratio`, `policy_denials`, and `thrashing_count`.
- **Token & cache economics:** check `cache_hit_ratio`, `avg_llm_requests_per_shift`, `direct_work_tokens`, and `all_in_tokens_per_completed_work`.
- **Delivery & review integrity:** check `first_pass_review_rate`, `avg_review_rounds`, `escalation_rate`, `changes_requested_rate`, and `post_merge_miss_rate`.

## 2. Diagnose Root Causes & Take Structural Action
| Observed Signal | Structural Fix |
|---|---|
| `noop_ratio > 0.5` | Lengthen over-eager `timer.set` intervals or narrow noisy `subscription.set` patterns. |
| `first_pass_review_rate < 0.7` or `avg_review_rounds > 1.5` | Clarify acceptance criteria, add deterministic `.sourdough/checks.json` checks, or distill recurring review critiques into a shared `.agents/skills/<slug>/SKILL.md`. |
| `post_merge_miss_rate > 0.25` | Tighten independent reviewer checklists and verify `expected_outcome` is falsifiable before work starts. |
| `thrashing_count > 0` or `policy_denials > 2` | Fix missing scoped permissions or broken tool-usage habits in the employee's `AGENTS.md` / skills. |
| Sustained zero output or obsolete role | Update `mission` / `execution_profile_ref` via `agent.update`, or retire cleanly (`agent.update(mode="retire")`). |

## 3. Close the Loop
- Record retrospective findings in a concise `work.comment(kind="status_update")` or `work.record_outcome`, spawning explicit `follow_ups` only for structural fixes that pay for their token cost.
- Promote proven cross-role improvements via `work/<id>/skill-<slug>` for peer review.
