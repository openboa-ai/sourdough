# {System} architecture

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {approved purpose, requirement IDs, constraints and decision records}

## Decision and scope

{Who relies on this design and what can they accomplish? State the main constraint, the chosen boundary, its cost and the observation that would favor the strongest alternative. Mark proposed and observed parts at a specific revision.}

## System context

{Distinguish authority from deployment. Adapt this drawing to the actual actors, resources and dependencies.}

```text
[Caller] -- request and identity --> [Decision owner] -- authorized write --> [State]
[Decision owner] -- effect request --> [Last guard] -- permitted action --> [Effect]
[Effect] -- observation --> [Observer] -- independent result --> [Caller]
```

{Identify the sole writer, the host's responsibilities and exclusions. Label each crossing with direction, purpose, protocol and trust. Mark unknown links in the diagram.}

{Explain the diagram in words. Walk the refusal and interruption paths too. Name the component that can still refuse the effect after the last write.}

## Responsibilities and ownership

{When delegating detailed work, name the outcomes the agent may deliver,
the constraints it must preserve and the exact decisions to return to the
owner. Use the optional delegation block from templates/design/README.md.}

{Expand one critical path into logical components. Verify runtime isolation separately from logical ownership. Identify shared processes, storage or limits and link their actual placement where relevant. Which operations fail together if a dependency disappears?}

| Component | Decision or effect | State and sole writer | Consumer and contract | Failure impact |
|---|---|---|---|---|
| {name and design} | {responsibility} | {owner or stateless} | {caller and clause} | {lost and surviving capabilities} |

## End-to-end behavior

| Path | Authority and input | State owner and write | Independent observation | What the caller can do |
|---|---|---|---|---|
| Success | {case ID and prior state} | {commit point} | {confirmation at the destination} | {visible result} |
| Refusal | {one changed precondition} | {prevented effect} | {how absence is checked} | {safe next step} |
| Interruption | {point of uncertainty} | {possible outcomes} | {how to tell them apart} | {who reconciles before retry} |

{For a required refusal, change only the deciding precondition. If work can be interrupted, stop just before and after the effect. Where can an observer distinguish no effect, a completed effect and an unresolved outcome? Who reconciles it before resuming?}

## Constraints and evidence

| Requirement | Mechanism and cost | Limiting assumption | Independent check |
|---|---|---|---|
| {ID and target with units} | {what enforces it} | {load or fault boundary} | {case, model or evaluation and failure signal} |

{Link the decisions, component entry points, security controls, deployment constraints and formal claims that apply. For each unresolved risk, name the owner, blocked decision and evidence needed.}
