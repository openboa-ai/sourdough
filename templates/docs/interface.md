# {Boundary} interface contract

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {producer, consumers, requirement IDs and authoritative definition}

## Boundary and compatibility

{Identify the public symbol, command, file format or channel. Link the executable definition, its owner and generated reference if available. State direction, transport where applicable, how each participant is identified and which actions it may request.}

{Which versions must work together? Name a breaking change, the migration path and the evidence needed to retire an older contract. Keep field definitions in their owning schema.}

## Operations

| Operation or event | Producer → consumer | Input and output | Success boundary | Error contract |
|---|---|---|---|---|
| {stable ID} | {participants} | {type or schema symbols} | {what acceptance means and how completion is observed} | {typed failure} |

## Delivery and reads

{Walk the same request through both endpoints after a lost reply. Show what
the provider does with the original ID and a changed payload, what it can
still look up, and how long it retains that information. Show what the
consumer reads, when it stops and who reconciles unknown results. Mark
unspecified provider guarantees as open questions with a blocking decision.}

{For local calls, define ownership of arguments and results, permitted mutation and cancellation if supported. For reads, specify consistency and freshness. For paged results, how does a caller detect missing data and resume?}

{For messages and remote calls, define identity, ordering scope, cancellation, deadline, retry limit and duplicate handling. After a lost response, where can the caller verify the original effect before another attempt? For streams, cover offsets, gaps, retention, replay and resynchronization.}

## Failure and recovery

| Condition | Observable response | Provider duty and limit | Safe caller action and limit |
|---|---|---|---|
| {invalid or denied request} | {specific rejection} | {prevent the effect and identify the observation point} | {correct input or stop} |
| {conflict, delay or cancellation} | {state or missing reply} | {original effect, retained identity and recovery window} | {lookup, deadline and handoff} |

{Test the two sides separately. If the provider cannot promise a lookup through the caller's deadline, name the missing agreement and the action on hold.}

## Conformance

{Show what each endpoint validates. Point to executable examples. If a sample must be copied here, check its rendered values against the actual fixture in the consumer's notation. Link valid and invalid fixtures, a compatibility test between supported versions and a trace matching the caller's observation to the actual result.}
