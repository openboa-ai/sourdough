---- MODULE OutboundGateway_MutantCrossMonth ----
\* Deliberate negative mutant: FounderReconcile refunds from currentMonth instead of actionWindow[a].
\* MUST fail TLC with exit=12 violating NoNegativeBudget / BudgetConservation.
EXTENDS OutboundGateway

BuggyFounderReconcile(a) ==
    /\ actionStatus[a] = "unknown"
    /\ reconcilePending[a]
    /\ actionStatus' = [actionStatus EXCEPT ![a] = "reconciled"]
    /\ reconcilePending' = [reconcilePending EXCEPT ![a] = FALSE]
    /\ IF upstreamDone[a] = "rejected" /\ budgetReserved[a]
       THEN /\ budgetReserved' = [budgetReserved EXCEPT ![a] = FALSE]
            /\ budget' = [budget EXCEPT ![currentMonth] = @ - Cost(a)]
       ELSE UNCHANGED <<budgetReserved, budget>>
    /\ UNCHANGED <<companyStatus, currentMonth, actionWindow, approvalPending,
                   fulfillmentPending, circuitBrokenStart, inflight, upstreamDone>>

MutantNext ==
    \/ \E a \in Actions :
         \/ AgentSubmitAuto(a)
         \/ AgentSubmitHeld(a)
         \/ IdempotentRetry(a)
         \/ FounderApproveHeld(a)
         \/ FounderRejectHeld(a)
         \/ CompleteSuccess(a)
         \/ CompleteFailure(a)
         \/ TimeoutOrDrop(a)
         \/ BuggyFounderReconcile(a)
    \/ PauseCompany
    \/ ResumeCompany
    \/ ServerCrashAndRecover
    \/ MonthRollover
    \/ TerminalIdle
====
