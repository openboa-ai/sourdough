---- MODULE OutboundGateway_MutantBypassCircuit ----
\* Deliberate negative mutant: FounderApproveHeld skips assert_no_unknown_blocking_actions_tx.
\* MUST fail TLC with exit=12 violating CircuitBreakerRespected.
EXTENDS OutboundGateway

BuggyFounderApproveHeld(a) ==
    /\ companyStatus = "active"
    /\ actionStatus[a] = "held"
    /\ approvalPending[a]
    /\ actionStatus' = [actionStatus EXCEPT ![a] = "executing"]
    /\ approvalPending' = [approvalPending EXCEPT ![a] = FALSE]
    /\ fulfillmentPending' = [fulfillmentPending EXCEPT ![a] = TRUE]
    /\ budgetReserved' = [budgetReserved EXCEPT ![a] = TRUE]
    /\ actionWindow' = [actionWindow EXCEPT ![a] = currentMonth]
    /\ budget' = [budget EXCEPT ![currentMonth] = @ + Cost(a)]
    /\ inflight' = inflight \cup {a}
    /\ circuitBrokenStart' = (circuitBrokenStart \/ HasUnknown)
    /\ UNCHANGED <<companyStatus, currentMonth, reconcilePending, upstreamDone>>

MutantNext ==
    \/ \E a \in Actions :
         \/ AgentSubmitAuto(a)
         \/ AgentSubmitHeld(a)
         \/ IdempotentRetry(a)
         \/ BuggyFounderApproveHeld(a)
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
====
