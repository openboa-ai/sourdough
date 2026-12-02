# Choose the next useful job

Document Class: **Normative Feature Intent** · [Work and Agent communication](../README.md) · [Documentation Index](../../../../README.md) · [Development lifecycle](../../../../engineering/lifecycle.md)

Primary Capability: [Choose and perform work](../../../../capabilities.md#judgment).

## Operating need

Given the charter, obligations, available observations and cost, the Agent identifies work without a board message. A work decision retains typed evidence references and their revisions; a profile, not the work service, interprets their contents.

The company must also make room for discovery when no task has been assigned. A standing responsibility can make a bounded review eligible; the Agent decides whether the available evidence warrants new work, a request to a colleague, a later check or no action.

## Observable outcome

A decision cites available evidence, selects an action or a justified wait and leaves a condition that prompts further work.

Persist the decision and next wake together. After recovery, the original Agent continues on its bound runtime profile and makes a fresh judgment from authoritative recovered records; a different Agent receives an explicit handoff rather than inheriting identity or private context.

An ordinary scheduled review can reveal an economic deterioration even without an incident or board-created assignment. The employee chooses what to examine and whether to act; the work service preserves the trigger, evidence and follow-up without interpreting business-specific values.

## Scope of discretion

The Agent can investigate, act, wait or delegate within its grant. The `trading` `DomainPlugin` additionally enables trading proposals.

## Development changes

- [Record a decision and its next condition](decide/spec.md)
- [Continue a duty after a committed result](continue-after-result/spec.md)
- [Activate an Agent for a company responsibility](activate/spec.md)

Review this intent against the company outcome above. Evidence for implementation, regression and operating behavior belongs to the individual changes; cross-feature acceptance belongs to the company map.
