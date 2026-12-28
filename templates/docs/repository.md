# Repository maintenance

Use these outlines to update existing files in place. Read the nearest
instructions first. Preserve generated sections and their source of truth.

| Record | Keep visible | Verify |
|---|---|---|
| [README](../../README.md) | Product promise, scope, first working example and documentation entry | Reproduce the example in a fresh checkout. |
| [Judgment](../../TASTE.md) and [principles](../../PRINCIPLES.md) | Decision criteria, counterexamples and boundaries | Reconcile managed sections with the source that maintains them. |
| [Purpose](../../WHITEPAPER.md) | Beneficiary, limits, first proof and accountable owner | Keep the draft marker until the decision is made. |
| [Agent instructions](../../AGENTS.md) | First observation, local commands and when to stop | Give a new session the task without directions. Check what it actually did. |
| Scoped instructions | Language contract plus the component's local verification commands | [Preview initialization](../../docs/starter.md) and preserve custom content. |
| [Contributions](../../CONTRIBUTING.md) | Branch, commit, PR and review rules | Check a representative good contribution and a close error. |
| [Lifecycle](../../docs/sdlc.md) | Owners, transitions, decisions and release conditions | Compare local checks to CI and the effective merge rules. |
| [Security](../../SECURITY.md) | Supported scope and private reporting | Check the destination without sending a report. |

## Handoff across sessions

Use the existing issue, PR or work record. Keep the frozen change separate.

- **Goal and boundaries** {outcome, preserved behavior and explicit exclusions}
- **Last observation** {revision, pending edits, command, environment and case results}
- **Open effects** {operation ID, destination, last known state, lookup and retry condition}
- **Next action** {first safe check, owner of any blocked decision and independent work}

At restart inspect the actual checkout and operation history, including attempts
after the checkpoint. At completion match each case to an observed result for the
specific revision and environment. Link the [run record](record.md) if evidence
must be retained. Distinguish local success, integration, installation and use.
