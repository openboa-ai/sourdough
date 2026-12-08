---
name: code-mode-batching
description: Batch 2+ Company OS queries, work updates, or ledger/usage reconciliations into one Python script using stdlib `sourdough_client` instead of sequential `sd call` turns.
status: active
version: "1.0.0"
source_refs:
  - docs/platform/tools-and-gateway.md
  - docs/reference/cli-and-actions.md
negative_triggers:
  - Do not use for a single simple action call where one `sd call` is already sufficient.
  - Do not bypass `--dry-run` or deterministic `--idempotency-key` rules on mutating financial or external actions.
---

# Native Python Code Mode Batching (`sourdough_client`)

When a task requires **2 or more** Company OS calls (for example: listing work items + fetching details, creating a parent initiative with child works, reconciling `usage.report` + `outbox.list` + `ledger.accounts`, or inspecting team status), run **one** `python3 -c` command using the pre-installed stdlib `sourdough_client` instead of spending multiple LLM turns on sequential `sd call` invocations.

## Quick Pattern

```bash
python3 -c '
import json
import sourdough_client as sd

works = sd.call("work.list", {"concise": True})["data"]
agents = sd.call("agent.list", {"status": "active"})["data"]
print(json.dumps({
    "active_agents": [a["agent_id"] for a in agents["agents"]],
    "open_works": [w for w in works["items"] if w["status"] in ("triage", "open", "in_progress")],
}, indent=2))
'
```

## Rules
1. Always rely on `Wake Context` first — do not re-fetch a `work_id` already rendered in your shift prompt.
2. Treat the JSON returned by `work.create`, `work.update`, `work.comment`, `ledger.post`, and `company.publish` as the authoritative receipt; never add a redundant follow-up `work.get` just to confirm a write.
3. For exact multi-call recipes (batch work creation, company operational radar, 4-source financial reconciliation), inspect `references/recipes.py` in this skill directory.
4. Perform all monetary arithmetic in integer minor units (`minor_exponent = 6`, micro-dollars) — never floating-point dollars.
