---- MODULE OutboundGateway_MutantPauseCancel ----
\* Deliberate negative mutant: PauseCompany naively cancels in-flight actions and releases funds.
\* MUST fail TLC with exit=12 violating NoSilentRefundOnCommit.
EXTENDS OutboundGateway

BuggyPauseCompany ==
    /\ companyStatus = "active"
    /\ companyStatus' = "paused"
    /\ \E outcomes \in [inflight -> {"committed", "rejected"}] :
         upstreamDone' = [a \in Actions |-> IF a \in inflight THEN outcomes[a] ELSE upstreamDone[a]]
    /\ actionStatus' = [a \in Actions |-> IF a \in inflight THEN "cancelled" ELSE actionStatus[a]]
    /\ budgetReserved' = [a \in Actions |-> IF a \in inflight THEN FALSE ELSE budgetReserved[a]]
    /\ budget' = [m \in Months |-> SumSet({a \in Actions : budgetReserved'[a] /\ actionWindow[a] = m})]
    /\ fulfillmentPending' = [a \in Actions |-> IF a \in inflight THEN FALSE ELSE fulfillmentPending[a]]
    /\ inflight' = {}
    /\ UNCHANGED <<currentMonth, actionWindow, approvalPending, reconcilePending, circuitBrokenStart>>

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
         \/ FounderReconcile(a)
    \/ BuggyPauseCompany
    \/ ResumeCompany
    \/ ServerCrashAndRecover
    \/ MonthRollover
    \/ TerminalIdle
====
