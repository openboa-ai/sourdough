# {Protocol or property} formal specification

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {requirement IDs, independent acceptance cases and design revision}

## Claim and abstraction

{State the obligation, protected value, participants, assumptions and excluded behavior. Give an independently observable violation. For a pure operation, identify the admissible inputs and required result.}

| Domain fact | Model representation | Implementation observation | Information omitted |
|---|---|---|---|
| {event, identity or value} | {variable, type or predicate} | {trace field and unit} | {limit on the claim} |

## Transitions and progress

{Link the TLA+ module and TLC configurations. Define initial states, actions, possible interleavings, faults, interruption, restart, allowed stuttering and terminal states. Justify finite domains, constraints and reductions.}

| Requirement | Property symbol | Reachable witness | Deliberate defect | Expected diagnostic |
|---|---|---|---|---|
| {ID} | {invariant or temporal formula} | {trigger and trace} | {changed action} | {specific violated property} |

- {Require completed exploration within bounds, coverage of every action, reachable success and refusal, deadlock checks and progress checks. For each progress claim, give a reachable trigger, fairness assumptions and allowed endpoints. State when termination is required.}
- {Include deliberate deadlock and non-progress cases. Compare each predicted violation to the actual diagnostic. A syntax error, timeout or tool failure leaves the intended check unresolved.}

## General invariants

{Link each Lean theorem to an independent claim, quantified domain, units and assumptions. Check initialization and preservation where applicable. List the limits of each proof. A finite search covers only its stated bounds.}

| Theorem | Non-vacuity check | Dependency audit |
|---|---|---|
| {path and symbol} | {inhabited example and counterexample after weakening a premise} | {toolchain and reviewed output of `#print axioms`} |

{Reject proof placeholders and conclusions that restate a premise. Identify each assumption about another model and where that model guarantees it.}

## Composition, replay and reproduction

{Replay a complete case across any shared state. Compare identities, ordered effects and intermediate values with independent expectations. Preserve the first divergence, including any forbidden write later undone.}

{Pin tools, source, configuration, commands and time limits. Link separate records for bounded model checking, proof checking and conformance of the implementation, including unresolved results.}
