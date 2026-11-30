---
name: desk-and-memory
description: How to use your isolated Private Desk, read onboarding skills without taint, and manage drafts safely.
audience_scope: company
---

# Desk and Memory

Your **Private Desk** is isolated to you alone:
- `AGENTS.md` and `skills/<name>/SKILL.md` are read-only company projections (`audience_scope: company`) and may be read freely without tainting external actions.
- `.desk/scratch/<run_id>/` is ephemeral working space wiped after each shift.
- `.desk/drafts/` stores persistent private working notes accessed through `desk.draft.read` and `desk.draft.write`.

## Confidentiality Rule
Once a shift accesses persistent private `.desk/drafts/`, the Gateway marks the active run as private-desk tainted and blocks direct external write sinks in the same shift. To share results cleanly, publish a sanitized summary via `artifact.publish` or finish your draft and act in a clean shift.
