// Single-source Quint formal protocol model for Sourdough's OutboundExecutor + ProposalService.
// Verified by scripts/verify_formal.py (50,000-sample Rust simulation, milestone observations,
// negative mutants) and replayed live via ephemeral ITF traces in test_outbound_formal_mbt.py.
module outbound_gateway {
  type ActionStatus =
    | SNone
    | SHeld
    | SExecuting
    | SSucceeded
    | SFailed
    | SUnknown
    | SReconciled
    | SCancelled

  type UpstreamTruth = UNone | UCommitted | URejected

  val ACTIONS: Set[str] = Set("a1", "a2")
  val MONTHS: Set[str] = Set("m1", "m2")
  val AUTO_APPROVE_CAP: int = 2
  val MONTHLY_CAP: int = 3

  pure def costOf(a: str): int = if (a == "a1") 2 else 3

  // Persistent SQLite state
  var companyStatus: str
  var currentMonth: str
  var budget: str -> int
  var actionStatus: str -> ActionStatus
  var budgetReserved: str -> bool
  var actionWindow: str -> str
  var approvalPending: str -> bool
  var reconcilePending: str -> bool
  var fulfillmentPending: str -> bool
  var circuitBrokenStart: bool

  // Volatile process state
  var inflight: Set[str]

  // World truth + trace step descriptor for live pytest ITF replay
  var upstreamDone: str -> UpstreamTruth
  var lastOp: { kind: str, target: str, outcome: str }

  pure def hasUnknown(st: str -> ActionStatus): bool =
    ACTIONS.exists(a => st.get(a) == SUnknown)

  pure def sumReservedIn(m: str, res: str -> bool, win: str -> str): int =
    ACTIONS.fold(0, (acc, a) =>
      if (res.get(a) and win.get(a) == m) acc + costOf(a) else acc
    )

  action init = all {
    companyStatus' = "active",
    currentMonth' = "m1",
    budget' = Map("m1" -> 0, "m2" -> 0),
    actionStatus' = Map("a1" -> SNone, "a2" -> SNone),
    budgetReserved' = Map("a1" -> false, "a2" -> false),
    actionWindow' = Map("a1" -> "none", "a2" -> "none"),
    approvalPending' = Map("a1" -> false, "a2" -> false),
    reconcilePending' = Map("a1" -> false, "a2" -> false),
    fulfillmentPending' = Map("a1" -> false, "a2" -> false),
    circuitBrokenStart' = false,
    inflight' = Set(),
    upstreamDone' = Map("a1" -> UNone, "a2" -> UNone),
    lastOp' = { kind: "init", target: "", outcome: "" },
  }

  action agentSubmitAuto(a: str): bool = all {
    companyStatus == "active",
    actionStatus.get(a) == SNone,
    not(hasUnknown(actionStatus)),
    costOf(a) <= AUTO_APPROVE_CAP,
    budget.get(currentMonth) + costOf(a) <= MONTHLY_CAP,
    actionStatus' = actionStatus.set(a, SExecuting),
    budgetReserved' = budgetReserved.set(a, true),
    actionWindow' = actionWindow.set(a, currentMonth),
    budget' = budget.set(currentMonth, budget.get(currentMonth) + costOf(a)),
    inflight' = inflight.union(Set(a)),
    circuitBrokenStart' = (circuitBrokenStart or hasUnknown(actionStatus)),
    lastOp' = { kind: "agent_submit_auto", target: a, outcome: "" },
    companyStatus' = companyStatus,
    currentMonth' = currentMonth,
    approvalPending' = approvalPending,
    reconcilePending' = reconcilePending,
    fulfillmentPending' = fulfillmentPending,
    upstreamDone' = upstreamDone,
  }

  action agentSubmitHeld(a: str): bool = all {
    companyStatus == "active",
    actionStatus.get(a) == SNone,
    not(hasUnknown(actionStatus)),
    costOf(a) > AUTO_APPROVE_CAP or budget.get(currentMonth) + costOf(a) > MONTHLY_CAP,
    actionStatus' = actionStatus.set(a, SHeld),
    approvalPending' = approvalPending.set(a, true),
    lastOp' = { kind: "agent_submit_held", target: a, outcome: "" },
    companyStatus' = companyStatus,
    currentMonth' = currentMonth,
    budget' = budget,
    budgetReserved' = budgetReserved,
    actionWindow' = actionWindow,
    reconcilePending' = reconcilePending,
    fulfillmentPending' = fulfillmentPending,
    circuitBrokenStart' = circuitBrokenStart,
    inflight' = inflight,
    upstreamDone' = upstreamDone,
  }

  action idempotentRetry(a: str): bool = all {
    companyStatus == "active",
    actionStatus.get(a) != SNone,
    lastOp' = { kind: "idempotent_retry", target: a, outcome: "" },
    companyStatus' = companyStatus,
    currentMonth' = currentMonth,
    budget' = budget,
    actionStatus' = actionStatus,
    budgetReserved' = budgetReserved,
    actionWindow' = actionWindow,
    approvalPending' = approvalPending,
    reconcilePending' = reconcilePending,
    fulfillmentPending' = fulfillmentPending,
    circuitBrokenStart' = circuitBrokenStart,
    inflight' = inflight,
    upstreamDone' = upstreamDone,
  }

  action founderApproveHeld(a: str): bool = all {
    companyStatus == "active",
    actionStatus.get(a) == SHeld,
    approvalPending.get(a),
    not(hasUnknown(actionStatus)),
    actionStatus' = actionStatus.set(a, SExecuting),
    approvalPending' = approvalPending.set(a, false),
    fulfillmentPending' = fulfillmentPending.set(a, true),
    budgetReserved' = budgetReserved.set(a, true),
    actionWindow' = actionWindow.set(a, currentMonth),
    budget' = budget.set(currentMonth, budget.get(currentMonth) + costOf(a)),
    inflight' = inflight.union(Set(a)),
    circuitBrokenStart' = (circuitBrokenStart or hasUnknown(actionStatus)),
    lastOp' = { kind: "founder_approve_held", target: a, outcome: "" },
    companyStatus' = companyStatus,
    currentMonth' = currentMonth,
    reconcilePending' = reconcilePending,
    upstreamDone' = upstreamDone,
  }

  action founderRejectHeld(a: str): bool = all {
    actionStatus.get(a) == SHeld,
    approvalPending.get(a),
    actionStatus' = actionStatus.set(a, SCancelled),
    approvalPending' = approvalPending.set(a, false),
    lastOp' = { kind: "founder_reject_held", target: a, outcome: "" },
    companyStatus' = companyStatus,
    currentMonth' = currentMonth,
    budget' = budget,
    budgetReserved' = budgetReserved,
    actionWindow' = actionWindow,
    reconcilePending' = reconcilePending,
    fulfillmentPending' = fulfillmentPending,
    circuitBrokenStart' = circuitBrokenStart,
    inflight' = inflight,
    upstreamDone' = upstreamDone,
  }

  action completeSuccess(a: str): bool = all {
    inflight.contains(a),
    actionStatus.get(a) == SExecuting,
    upstreamDone.get(a) == UNone,
    actionStatus' = actionStatus.set(a, SSucceeded),
    upstreamDone' = upstreamDone.set(a, UCommitted),
    fulfillmentPending' = fulfillmentPending.set(a, false),
    inflight' = inflight.exclude(Set(a)),
    lastOp' = { kind: "complete_success", target: a, outcome: "committed" },
    companyStatus' = companyStatus,
    currentMonth' = currentMonth,
    budget' = budget,
    budgetReserved' = budgetReserved,
    actionWindow' = actionWindow,
    approvalPending' = approvalPending,
    reconcilePending' = reconcilePending,
    circuitBrokenStart' = circuitBrokenStart,
  }

  action completeFailure(a: str): bool = all {
    inflight.contains(a),
    actionStatus.get(a) == SExecuting,
    upstreamDone.get(a) == UNone,
    actionStatus' = actionStatus.set(a, SFailed),
    upstreamDone' = upstreamDone.set(a, URejected),
    budgetReserved' = budgetReserved.set(a, false),
    budget' = budget.set(actionWindow.get(a), budget.get(actionWindow.get(a)) - costOf(a)),
    fulfillmentPending' = fulfillmentPending.set(a, false),
    inflight' = inflight.exclude(Set(a)),
    lastOp' = { kind: "complete_failure", target: a, outcome: "rejected" },
    companyStatus' = companyStatus,
    currentMonth' = currentMonth,
    actionWindow' = actionWindow,
    approvalPending' = approvalPending,
    reconcilePending' = reconcilePending,
    circuitBrokenStart' = circuitBrokenStart,
  }

  action timeoutOrDrop(a: str): bool = {
    nondet truth = oneOf(Set(UCommitted, URejected))
    val label = if (truth == UCommitted) "committed" else "rejected"
    all {
      inflight.contains(a),
      actionStatus.get(a) == SExecuting,
      upstreamDone.get(a) == UNone,
      upstreamDone' = upstreamDone.set(a, truth),
      actionStatus' = actionStatus.set(a, SUnknown),
      reconcilePending' = reconcilePending.set(a, true),
      fulfillmentPending' = fulfillmentPending.set(a, false),
      inflight' = inflight.exclude(Set(a)),
      lastOp' = { kind: "timeout_or_drop", target: a, outcome: label },
      companyStatus' = companyStatus,
      currentMonth' = currentMonth,
      budget' = budget,
      budgetReserved' = budgetReserved,
      actionWindow' = actionWindow,
      approvalPending' = approvalPending,
      circuitBrokenStart' = circuitBrokenStart,
    }
  }

  action pauseCompany: bool = {
    nondet t1 = oneOf(Set(UCommitted, URejected))
    nondet t2 = oneOf(Set(UCommitted, URejected))
    val truthFor = Map("a1" -> t1, "a2" -> t2)
    all {
      companyStatus == "active",
      companyStatus' = "paused",
      upstreamDone' = ACTIONS.mapBy(a => if (inflight.contains(a)) truthFor.get(a) else upstreamDone.get(a)),
      actionStatus' = ACTIONS.mapBy(a => if (inflight.contains(a)) SUnknown else actionStatus.get(a)),
      reconcilePending' = ACTIONS.mapBy(a => if (inflight.contains(a)) true else reconcilePending.get(a)),
      fulfillmentPending' = ACTIONS.mapBy(a => if (inflight.contains(a)) false else fulfillmentPending.get(a)),
      inflight' = Set(),
      lastOp' = { kind: "pause_company", target: "", outcome: "" },
      currentMonth' = currentMonth,
      budget' = budget,
      budgetReserved' = budgetReserved,
      actionWindow' = actionWindow,
      approvalPending' = approvalPending,
      circuitBrokenStart' = circuitBrokenStart,
    }
  }

  action resumeCompany: bool = all {
    companyStatus == "paused",
    companyStatus' = "active",
    lastOp' = { kind: "resume_company", target: "", outcome: "" },
    currentMonth' = currentMonth,
    budget' = budget,
    actionStatus' = actionStatus,
    budgetReserved' = budgetReserved,
    actionWindow' = actionWindow,
    approvalPending' = approvalPending,
    reconcilePending' = reconcilePending,
    fulfillmentPending' = fulfillmentPending,
    circuitBrokenStart' = circuitBrokenStart,
    inflight' = inflight,
    upstreamDone' = upstreamDone,
  }

  action serverCrashAndRecover: bool = {
    nondet t1 = oneOf(Set(UCommitted, URejected))
    nondet t2 = oneOf(Set(UCommitted, URejected))
    val truthFor = Map("a1" -> t1, "a2" -> t2)
    all {
      inflight.size() > 0,
      upstreamDone' = ACTIONS.mapBy(a => if (inflight.contains(a)) truthFor.get(a) else upstreamDone.get(a)),
      actionStatus' = ACTIONS.mapBy(a => if (actionStatus.get(a) == SExecuting) SUnknown else actionStatus.get(a)),
      reconcilePending' = ACTIONS.mapBy(a => if (actionStatus.get(a) == SExecuting) true else reconcilePending.get(a)),
      fulfillmentPending' = ACTIONS.mapBy(a => if (actionStatus.get(a) == SExecuting) false else fulfillmentPending.get(a)),
      inflight' = Set(),
      lastOp' = { kind: "server_crash_recover", target: "", outcome: "" },
      companyStatus' = companyStatus,
      currentMonth' = currentMonth,
      budget' = budget,
      budgetReserved' = budgetReserved,
      actionWindow' = actionWindow,
      approvalPending' = approvalPending,
      circuitBrokenStart' = circuitBrokenStart,
    }
  }

  action monthRollover: bool = all {
    currentMonth == "m1",
    currentMonth' = "m2",
    lastOp' = { kind: "month_rollover", target: "", outcome: "" },
    companyStatus' = companyStatus,
    budget' = budget,
    actionStatus' = actionStatus,
    budgetReserved' = budgetReserved,
    actionWindow' = actionWindow,
    approvalPending' = approvalPending,
    reconcilePending' = reconcilePending,
    fulfillmentPending' = fulfillmentPending,
    circuitBrokenStart' = circuitBrokenStart,
    inflight' = inflight,
    upstreamDone' = upstreamDone,
  }

  action founderReconcile(a: str): bool = {
    val isRej = upstreamDone.get(a) == URejected
    val shouldRefund = isRej and budgetReserved.get(a)
    val win = actionWindow.get(a)
    all {
      actionStatus.get(a) == SUnknown,
      reconcilePending.get(a),
      actionStatus' = actionStatus.set(a, SReconciled),
      reconcilePending' = reconcilePending.set(a, false),
      budgetReserved' = if (shouldRefund) budgetReserved.set(a, false) else budgetReserved,
      budget' = if (shouldRefund) budget.set(win, budget.get(win) - costOf(a)) else budget,
      lastOp' = { kind: "founder_reconcile", target: a, outcome: if (isRej) "failed" else "succeeded" },
      companyStatus' = companyStatus,
      currentMonth' = currentMonth,
      actionWindow' = actionWindow,
      approvalPending' = approvalPending,
      fulfillmentPending' = fulfillmentPending,
      circuitBrokenStart' = circuitBrokenStart,
      inflight' = inflight,
      upstreamDone' = upstreamDone,
    }
  }

  action step = {
    nondet a = oneOf(ACTIONS)
    any {
      agentSubmitAuto(a),
      agentSubmitHeld(a),
      idempotentRetry(a),
      founderApproveHeld(a),
      founderRejectHeld(a),
      completeSuccess(a),
      completeFailure(a),
      timeoutOrDrop(a),
      founderReconcile(a),
      pauseCompany,
      resumeCompany,
      serverCrashAndRecover,
      monthRollover,
    }
  }

  // ---- Deliberate Negative Mutant Steps (Anti-Gaming Gate) ----
  action buggyCrossMonthReconcile(a: str): bool = {
    val isRej = upstreamDone.get(a) == URejected
    val shouldRefund = isRej and budgetReserved.get(a)
    all {
      actionStatus.get(a) == SUnknown,
      reconcilePending.get(a),
      actionStatus' = actionStatus.set(a, SReconciled),
      reconcilePending' = reconcilePending.set(a, false),
      budgetReserved' = if (shouldRefund) budgetReserved.set(a, false) else budgetReserved,
      budget' = if (shouldRefund) budget.set(currentMonth, budget.get(currentMonth) - costOf(a)) else budget,
      lastOp' = { kind: "buggy_reconcile", target: a, outcome: "" },
      companyStatus' = companyStatus,
      currentMonth' = currentMonth,
      actionWindow' = actionWindow,
      approvalPending' = approvalPending,
      fulfillmentPending' = fulfillmentPending,
      circuitBrokenStart' = circuitBrokenStart,
      inflight' = inflight,
      upstreamDone' = upstreamDone,
    }
  }

  action mutantCrossMonthStep = {
    nondet a = oneOf(ACTIONS)
    any {
      agentSubmitAuto(a),
      agentSubmitHeld(a),
      founderApproveHeld(a),
      timeoutOrDrop(a),
      monthRollover,
      buggyCrossMonthReconcile(a),
    }
  }

  action buggyPauseCancel: bool = {
    nondet truth = oneOf(Set(UCommitted, URejected))
    val nextRes = ACTIONS.mapBy(a => if (inflight.contains(a)) false else budgetReserved.get(a))
    all {
      companyStatus == "active",
      companyStatus' = "paused",
      upstreamDone' = ACTIONS.mapBy(a => if (inflight.contains(a)) truth else upstreamDone.get(a)),
      actionStatus' = ACTIONS.mapBy(a => if (inflight.contains(a)) SCancelled else actionStatus.get(a)),
      budgetReserved' = nextRes,
      budget' = MONTHS.mapBy(m => sumReservedIn(m, nextRes, actionWindow)),
      fulfillmentPending' = ACTIONS.mapBy(a => if (inflight.contains(a)) false else fulfillmentPending.get(a)),
      inflight' = Set(),
      lastOp' = { kind: "buggy_pause", target: "", outcome: "" },
      currentMonth' = currentMonth,
      actionWindow' = actionWindow,
      approvalPending' = approvalPending,
      reconcilePending' = reconcilePending,
      circuitBrokenStart' = circuitBrokenStart,
    }
  }

  action mutantPauseCancelStep = {
    nondet a = oneOf(ACTIONS)
    any {
      agentSubmitAuto(a),
      agentSubmitHeld(a),
      founderApproveHeld(a),
      buggyPauseCancel,
      resumeCompany,
    }
  }

  action buggyApproveBypass(a: str): bool = all {
    companyStatus == "active",
    actionStatus.get(a) == SHeld,
    approvalPending.get(a),
    actionStatus' = actionStatus.set(a, SExecuting),
    approvalPending' = approvalPending.set(a, false),
    fulfillmentPending' = fulfillmentPending.set(a, true),
    budgetReserved' = budgetReserved.set(a, true),
    actionWindow' = actionWindow.set(a, currentMonth),
    budget' = budget.set(currentMonth, budget.get(currentMonth) + costOf(a)),
    inflight' = inflight.union(Set(a)),
    circuitBrokenStart' = (circuitBrokenStart or hasUnknown(actionStatus)),
    lastOp' = { kind: "buggy_approve", target: a, outcome: "" },
    companyStatus' = companyStatus,
    currentMonth' = currentMonth,
    reconcilePending' = reconcilePending,
    upstreamDone' = upstreamDone,
  }

  action mutantBypassCircuitStep = {
    nondet a = oneOf(ACTIONS)
    any {
      agentSubmitAuto(a),
      agentSubmitHeld(a),
      timeoutOrDrop(a),
      buggyApproveBypass(a),
    }
  }

  // ---- Non-Negotiable Safety Invariants ----
  val allInvariants: bool = all {
    MONTHS.forall(m => budget.get(m) >= 0),
    MONTHS.forall(m => budget.get(m) == sumReservedIn(m, budgetReserved, actionWindow)),
    ACTIONS.forall(a => upstreamDone.get(a) == UCommitted implies budgetReserved.get(a)),
    ACTIONS.forall(a => upstreamDone.get(a) != UNone implies actionStatus.get(a) != SExecuting),
    ACTIONS.forall(a => (actionStatus.get(a) == SUnknown) == reconcilePending.get(a)),
    companyStatus == "paused" implies inflight.size() == 0,
    ACTIONS.forall(a => (actionStatus.get(a) == SExecuting) == inflight.contains(a)),
    ACTIONS.forall(a =>
      actionStatus.get(a) == SHeld implies
        (approvalPending.get(a) and not(budgetReserved.get(a)) and actionWindow.get(a) == "none")
    ),
    ACTIONS.forall(a => fulfillmentPending.get(a) implies actionStatus.get(a) == SExecuting),
    not(circuitBrokenStart),
  }

  // ---- Milestone Reachability Observations ----
  val reachedCrossMonthReconcile: bool =
    currentMonth == "m2" and
    ACTIONS.exists(a => actionStatus.get(a) == SReconciled and actionWindow.get(a) == "m1")

  val reachedPauseInterruptedUnknown: bool =
    companyStatus == "paused" and hasUnknown(actionStatus)

  val reachedCrashRecoveredUnknown: bool =
    lastOp.kind == "server_crash_recover" and hasUnknown(actionStatus)

  val reachedOverrideApprovedExecution: bool =
    budget.get("m1") > MONTHLY_CAP or budget.get("m2") > MONTHLY_CAP

  val reachedCompleteFailure: bool =
    ACTIONS.exists(a => actionStatus.get(a) == SFailed)

  val reachedTimeoutUnknown: bool =
    lastOp.kind == "timeout_or_drop" and hasUnknown(actionStatus)

  val reachedCircuitBreakerBlockedState: bool =
    companyStatus == "active" and
    hasUnknown(actionStatus) and
    ACTIONS.exists(a => actionStatus.get(a) == SHeld)

  val reachedApprovedSucceeded: bool =
    actionStatus.get("a2") == SSucceeded

  val reachedAutoSucceeded: bool =
    actionStatus.get("a1") == SSucceeded

  val reachedMonthlyCapHold: bool =
    actionStatus.get("a1") == SHeld

  val reachedTimeoutThenReconcile: bool =
    lastOp.kind == "founder_reconcile" and companyStatus == "active"
}
