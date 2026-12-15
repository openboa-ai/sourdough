---- MODULE OutboundGateway ----
\* Formal protocol model for Sourdough's OutboundExecutor + ProposalService financial reservation,
\* cross-month budget_window_key conservation, UNKNOWN circuit breaker, 0ms Company Pause,
\* server crash startup recovery (start == recover), and query-first founder reconciliation.
\*
\* 1:1 vocabulary parity with src/sourdough/platform/schema.sql, company/outbound.py, company/proposals.py.
EXTENDS Integers, FiniteSets

CONSTANTS
    Actions,         \* e.g. {"a1", "a2"}
    Months,          \* e.g. {"m1", "m2"}
    FirstMonth,      \* "m1"
    SecondMonth,     \* "m2"
    AutoApproveCap,  \* financial_auto_approve_micros (scaled)
    MonthlyCap       \* financial_monthly_limit_micros (scaled)

Cost(a) == IF a = "a1" THEN 2 ELSE 3

VARIABLES
    \* Persistent state (SQLite WAL — survives crash)
    companyStatus,       \* "active" | "paused"
    currentMonth,        \* FirstMonth | SecondMonth
    budget,              \* [Months -> Int]: budget_windows.financial_committed_micros
    actionStatus,        \* [Actions -> {"none","held","executing","succeeded","failed","unknown","reconciled","cancelled"}]
    budgetReserved,      \* [Actions -> BOOLEAN]: external_actions.budget_reserved
    actionWindow,        \* [Actions -> Months \cup {"none"}]: external_actions.budget_window_key
    approvalPending,     \* [Actions -> BOOLEAN]: pending external_action approval proposal
    reconcilePending,    \* [Actions -> BOOLEAN]: pending unresolvable_deadlock reconcile proposal
    fulfillmentPending,  \* [Actions -> BOOLEAN]: approved proposal with fulfillment_status='pending'
    circuitBrokenStart,  \* BOOLEAN: ghost invariant detector (TRUE iff executing started while unknown existed)
    \* Volatile state (wiped on ServerCrash)
    inflight,            \* SUBSET Actions: OutboundExecutor._inflight
    \* External World (upstream connector ground truth)
    upstreamDone         \* [Actions -> {"none", "committed", "rejected"}]

vars == <<
    companyStatus, currentMonth, budget, actionStatus, budgetReserved, actionWindow,
    approvalPending, reconcilePending, fulfillmentPending, circuitBrokenStart,
    inflight, upstreamDone
>>

Statuses == {"none", "held", "executing", "succeeded", "failed", "unknown", "reconciled", "cancelled"}
HasUnknown == \E a \in Actions : actionStatus[a] = "unknown"

RECURSIVE SumSet(_)
SumSet(S) ==
    IF S = {} THEN 0
    ELSE LET x == CHOOSE a \in S : TRUE
         IN Cost(x) + SumSet(S \ {x})

ReservedInMonth(m) == {a \in Actions : budgetReserved[a] /\ actionWindow[a] = m}

TypeOK ==
    /\ companyStatus \in {"active", "paused"}
    /\ currentMonth \in Months
    /\ budget \in [Months -> -10..10]
    /\ actionStatus \in [Actions -> Statuses]
    /\ budgetReserved \in [Actions -> BOOLEAN]
    /\ actionWindow \in [Actions -> Months \cup {"none"}]
    /\ approvalPending \in [Actions -> BOOLEAN]
    /\ reconcilePending \in [Actions -> BOOLEAN]
    /\ fulfillmentPending \in [Actions -> BOOLEAN]
    /\ circuitBrokenStart \in BOOLEAN
    /\ inflight \subseteq Actions
    /\ upstreamDone \in [Actions -> {"none", "committed", "rejected"}]

Init ==
    /\ companyStatus = "active"
    /\ currentMonth = FirstMonth
    /\ budget = [m \in Months |-> 0]
    /\ actionStatus = [a \in Actions |-> "none"]
    /\ budgetReserved = [a \in Actions |-> FALSE]
    /\ actionWindow = [a \in Actions |-> "none"]
    /\ approvalPending = [a \in Actions |-> FALSE]
    /\ reconcilePending = [a \in Actions |-> FALSE]
    /\ fulfillmentPending = [a \in Actions |-> FALSE]
    /\ circuitBrokenStart = FALSE
    /\ inflight = {}
    /\ upstreamDone = [a \in Actions |-> "none"]

\* 1. Agent submits financial action eligible for autonomous execution (_prepare_outbound_tx)
AgentSubmitAuto(a) ==
    /\ companyStatus = "active"
    /\ actionStatus[a] = "none"
    /\ ~HasUnknown
    /\ Cost(a) <= AutoApproveCap
    /\ budget[currentMonth] + Cost(a) <= MonthlyCap
    /\ actionStatus' = [actionStatus EXCEPT ![a] = "executing"]
    /\ budgetReserved' = [budgetReserved EXCEPT ![a] = TRUE]
    /\ actionWindow' = [actionWindow EXCEPT ![a] = currentMonth]
    /\ budget' = [budget EXCEPT ![currentMonth] = @ + Cost(a)]
    /\ inflight' = inflight \cup {a}
    /\ circuitBrokenStart' = (circuitBrokenStart \/ HasUnknown)
    /\ UNCHANGED <<companyStatus, currentMonth, approvalPending, reconcilePending,
                   fulfillmentPending, upstreamDone>>

\* 2. Agent submits financial action requiring founder stop (_persist_held_action_tx)
AgentSubmitHeld(a) ==
    /\ companyStatus = "active"
    /\ actionStatus[a] = "none"
    /\ ~HasUnknown
    /\ (Cost(a) > AutoApproveCap \/ budget[currentMonth] + Cost(a) > MonthlyCap)
    /\ actionStatus' = [actionStatus EXCEPT ![a] = "held"]
    /\ approvalPending' = [approvalPending EXCEPT ![a] = TRUE]
    /\ UNCHANGED <<companyStatus, currentMonth, budget, budgetReserved, actionWindow,
                   reconcilePending, fulfillmentPending, circuitBrokenStart, inflight, upstreamDone>>

\* 3. Duplicate client_call_id retry (fail-closed task_not_running if blocked, else read-only replay)
IdempotentRetry(a) ==
    /\ companyStatus = "active"
    /\ actionStatus[a] # "none"
    /\ UNCHANGED vars

\* 4. Founder approves held action (_prepare_approved_held_tx; explicit override of MonthlyCap,
\*    still fail-closed on assert_no_unknown_blocking_actions_tx)
FounderApproveHeld(a) ==
    /\ companyStatus = "active"
    /\ actionStatus[a] = "held"
    /\ approvalPending[a]
    /\ ~HasUnknown
    /\ actionStatus' = [actionStatus EXCEPT ![a] = "executing"]
    /\ approvalPending' = [approvalPending EXCEPT ![a] = FALSE]
    /\ fulfillmentPending' = [fulfillmentPending EXCEPT ![a] = TRUE]
    /\ budgetReserved' = [budgetReserved EXCEPT ![a] = TRUE]
    /\ actionWindow' = [actionWindow EXCEPT ![a] = currentMonth]
    /\ budget' = [budget EXCEPT ![currentMonth] = @ + Cost(a)]
    /\ inflight' = inflight \cup {a}
    /\ circuitBrokenStart' = (circuitBrokenStart \/ HasUnknown)
    /\ UNCHANGED <<companyStatus, currentMonth, reconcilePending, upstreamDone>>

\* 5. Founder rejects held action (_cancel_held_external_action; allowed even while paused)
FounderRejectHeld(a) ==
    /\ actionStatus[a] = "held"
    /\ approvalPending[a]
    /\ actionStatus' = [actionStatus EXCEPT ![a] = "cancelled"]
    /\ approvalPending' = [approvalPending EXCEPT ![a] = FALSE]
    /\ UNCHANGED <<companyStatus, currentMonth, budget, budgetReserved, actionWindow,
                   reconcilePending, fulfillmentPending, circuitBrokenStart, inflight, upstreamDone>>

\* 6. Deterministic upstream success (settle_dispatched_action outcome="succeeded")
CompleteSuccess(a) ==
    /\ a \in inflight
    /\ actionStatus[a] = "executing"
    /\ upstreamDone[a] = "none"
    /\ actionStatus' = [actionStatus EXCEPT ![a] = "succeeded"]
    /\ upstreamDone' = [upstreamDone EXCEPT ![a] = "committed"]
    /\ fulfillmentPending' = [fulfillmentPending EXCEPT ![a] = FALSE]
    /\ inflight' = inflight \ {a}
    /\ UNCHANGED <<companyStatus, currentMonth, budget, budgetReserved, actionWindow,
                   approvalPending, reconcilePending, circuitBrokenStart>>

\* 7. Deterministic upstream rejection releases persisted actionWindow[a] (outcome="failed")
CompleteFailure(a) ==
    /\ a \in inflight
    /\ actionStatus[a] = "executing"
    /\ upstreamDone[a] = "none"
    /\ actionStatus' = [actionStatus EXCEPT ![a] = "failed"]
    /\ upstreamDone' = [upstreamDone EXCEPT ![a] = "rejected"]
    /\ budgetReserved' = [budgetReserved EXCEPT ![a] = FALSE]
    /\ budget' = [budget EXCEPT ![actionWindow[a]] = @ - Cost(a)]
    /\ fulfillmentPending' = [fulfillmentPending EXCEPT ![a] = FALSE]
    /\ inflight' = inflight \ {a}
    /\ UNCHANGED <<companyStatus, currentMonth, actionWindow, approvalPending,
                   reconcilePending, circuitBrokenStart>>

\* 8. World fault: network drop/timeout mid-flight -> fail-closed unknown + reconcile proposal
TimeoutOrDrop(a) ==
    /\ a \in inflight
    /\ actionStatus[a] = "executing"
    /\ upstreamDone[a] = "none"
    /\ \E outcome \in {"committed", "rejected"} :
         upstreamDone' = [upstreamDone EXCEPT ![a] = outcome]
    /\ actionStatus' = [actionStatus EXCEPT ![a] = "unknown"]
    /\ reconcilePending' = [reconcilePending EXCEPT ![a] = TRUE]
    /\ fulfillmentPending' = [fulfillmentPending EXCEPT ![a] = FALSE]
    /\ inflight' = inflight \ {a}
    /\ UNCHANGED <<companyStatus, currentMonth, budget, budgetReserved, actionWindow,
                   approvalPending, circuitBrokenStart>>

\* 9. 0ms Company Pause cancels all in-flight egress and settles them fail-closed to unknown
PauseCompany ==
    /\ companyStatus = "active"
    /\ companyStatus' = "paused"
    /\ \E outcomes \in [inflight -> {"committed", "rejected"}] :
         upstreamDone' = [a \in Actions |-> IF a \in inflight THEN outcomes[a] ELSE upstreamDone[a]]
    /\ actionStatus' = [a \in Actions |-> IF a \in inflight THEN "unknown" ELSE actionStatus[a]]
    /\ reconcilePending' = [a \in Actions |-> IF a \in inflight THEN TRUE ELSE reconcilePending[a]]
    /\ fulfillmentPending' = [a \in Actions |-> IF a \in inflight THEN FALSE ELSE fulfillmentPending[a]]
    /\ inflight' = {}
    /\ UNCHANGED <<currentMonth, budget, budgetReserved, actionWindow, approvalPending, circuitBrokenStart>>

\* 10. Company Resume
ResumeCompany ==
    /\ companyStatus = "paused"
    /\ companyStatus' = "active"
    /\ UNCHANGED <<currentMonth, budget, actionStatus, budgetReserved, actionWindow,
                   approvalPending, reconcilePending, fulfillmentPending, circuitBrokenStart,
                   inflight, upstreamDone>>

\* 11. World fault + startup recovery (reconcile_executing_actions_on_startup: start == recover)
ServerCrashAndRecover ==
    /\ inflight # {}
    /\ \E outcomes \in [inflight -> {"committed", "rejected"}] :
         upstreamDone' = [a \in Actions |-> IF a \in inflight THEN outcomes[a] ELSE upstreamDone[a]]
    /\ actionStatus' = [a \in Actions |-> IF actionStatus[a] = "executing" THEN "unknown" ELSE actionStatus[a]]
    /\ reconcilePending' = [a \in Actions |-> IF actionStatus[a] = "executing" THEN TRUE ELSE reconcilePending[a]]
    /\ fulfillmentPending' = [a \in Actions |-> IF actionStatus[a] = "executing" THEN FALSE ELSE fulfillmentPending[a]]
    /\ inflight' = {}
    /\ UNCHANGED <<companyStatus, currentMonth, budget, budgetReserved, actionWindow,
                   approvalPending, circuitBrokenStart>>

\* 12. UTC month rollover (m1 -> m2)
MonthRollover ==
    /\ currentMonth = FirstMonth
    /\ currentMonth' = SecondMonth
    /\ UNCHANGED <<companyStatus, budget, actionStatus, budgetReserved, actionWindow,
                   approvalPending, reconcilePending, fulfillmentPending, circuitBrokenStart,
                   inflight, upstreamDone>>

\* 13. Query-first founder reconciliation (_resolve_unknown_reconcile; allowed while paused)
FounderReconcile(a) ==
    /\ actionStatus[a] = "unknown"
    /\ reconcilePending[a]
    /\ actionStatus' = [actionStatus EXCEPT ![a] = "reconciled"]
    /\ reconcilePending' = [reconcilePending EXCEPT ![a] = FALSE]
    /\ IF upstreamDone[a] = "rejected" /\ budgetReserved[a]
       THEN /\ budgetReserved' = [budgetReserved EXCEPT ![a] = FALSE]
            /\ budget' = [budget EXCEPT ![actionWindow[a]] = @ - Cost(a)]
       ELSE UNCHANGED <<budgetReserved, budget>>
    /\ UNCHANGED <<companyStatus, currentMonth, actionWindow, approvalPending,
                   fulfillmentPending, circuitBrokenStart, inflight, upstreamDone>>

\* Terminal stutter so TLC checks genuine deadlocks on active states without false terminal alarms
TerminalIdle ==
    /\ \A a \in Actions : actionStatus[a] \in {"succeeded", "failed", "reconciled", "cancelled"}
    /\ UNCHANGED vars

Next ==
    \/ \E a \in Actions :
         \/ AgentSubmitAuto(a)
         \/ AgentSubmitHeld(a)
         \/ IdempotentRetry(a)
         \/ FounderApproveHeld(a)
         \/ FounderRejectHeld(a)
         \/ CompleteSuccess(a)
         \/ CompleteFailure(a)
         \/ TimeoutOrDrop(a)
         \/ FounderReconcile(a)
    \/ PauseCompany
    \/ ResumeCompany
    \/ ServerCrashAndRecover
    \/ MonthRollover
    \/ TerminalIdle

\* ================= Non-Negotiable Safety Invariants =================

NoNegativeBudget ==
    \A m \in Months : budget[m] >= 0

BudgetConservation ==
    \A m \in Months : budget[m] = SumSet(ReservedInMonth(m))

NoSilentRefundOnCommit ==
    \A a \in Actions : upstreamDone[a] = "committed" => budgetReserved[a]

NoBlindRetryAfterUpstream ==
    \A a \in Actions : upstreamDone[a] # "none" => actionStatus[a] # "executing"

UnknownMatchesReconcileProposal ==
    \A a \in Actions : (actionStatus[a] = "unknown") <=> reconcilePending[a]

PausedHasNoInflight ==
    companyStatus = "paused" => inflight = {}

ExecutingMatchesInflight ==
    \A a \in Actions : (actionStatus[a] = "executing") <=> (a \in inflight)

HeldHasZeroReservation ==
    \A a \in Actions : actionStatus[a] = "held" =>
        (approvalPending[a] /\ ~budgetReserved[a] /\ actionWindow[a] = "none")

FulfillmentOnlyWhileExecuting ==
    \A a \in Actions : fulfillmentPending[a] => actionStatus[a] = "executing"

CircuitBreakerRespected ==
    ~circuitBrokenStart

====
