// Single-source Quint formal protocol model for Sourdough's L2 Connector Commons Quota & P1 Reservation.
// Verified by scripts/verify_formal.py (50,000-sample Rust simulation, milestone observations,
// negative mutants) and replayed live via ephemeral ITF traces in test_commons_quota_formal_mbt.py.
module commons_quota {
  type CallStatus = CNone | CHeld | CExecuting | CSucceeded | CFailed | CUnknown | CCancelled

  val AGENTS: Set[str] = Set("ag1", "ag2")
  val WINDOWS: Set[str] = Set("w1", "w2")
  val AUTO_CALLS: Set[str] = Set("c1", "c2", "c3", "c4", "c5", "c6")
  val ALL_CALLS: Set[str] = Set("c1", "c2", "c3", "c4", "c5", "c6", "h1")

  val MAX_CALLS_TOTAL: int = 4
  val PER_AGENT_MAX_CALLS: int = 2
  val P1_RESERVED_CALLS: int = 1

  pure def agentOf(c: str): str =
    if (c == "c1" or c == "c2" or c == "c3") "ag1" else "ag2"

  pure def priorityOf(c: str): int =
    if (c == "c6") 1 else 2

  pure def isHeldCall(c: str): bool = c == "h1"

  // Persistent SQLite state (budget_windows + external_actions)
  var currentWindow: str
  var winCalls: str -> int
  var ag1Calls: str -> int
  var ag2Calls: str -> int
  var callStatus: str -> CallStatus
  var callWindow: str -> str

  // World truth counters (upstream requests actually transmitted) + trace descriptor
  var upstreamAutoTotal: str -> int
  var upstreamAutoNonP1: str -> int
  var upstreamAutoAg1: str -> int
  var upstreamAutoAg2: str -> int
  var upstreamOverride: str -> int
  var inflight: Set[str]
  var lastOp: { kind: str, target: str, outcome: str }

  pure def getAgentCalls(ag: str, w: str, a1: str -> int, a2: str -> int): int =
    if (ag == "ag1") a1.get(w) else a2.get(w)

  pure def quotaAllowed(prio: int, wCalls: int, aCalls: int): bool = all {
    wCalls < MAX_CALLS_TOTAL,
    aCalls < PER_AGENT_MAX_CALLS,
    if (prio == 1) true else wCalls < (MAX_CALLS_TOTAL - P1_RESERVED_CALLS),
  }

  pure def denyReason(prio: int, wCalls: int, aCalls: int): str =
    if (wCalls >= MAX_CALLS_TOTAL) "connector_rate_limit_exceeded"
    else if (prio != 1 and wCalls >= (MAX_CALLS_TOTAL - P1_RESERVED_CALLS)) "commons_reserved_for_p1"
    else "agent_rate_limit_exceeded"

  action init = all {
    currentWindow' = "w1",
    winCalls' = Map("w1" -> 0, "w2" -> 0),
    ag1Calls' = Map("w1" -> 0, "w2" -> 0),
    ag2Calls' = Map("w1" -> 0, "w2" -> 0),
    callStatus' = ALL_CALLS.mapBy(_ => CNone),
    callWindow' = ALL_CALLS.mapBy(_ => "none"),
    upstreamAutoTotal' = Map("w1" -> 0, "w2" -> 0),
    upstreamAutoNonP1' = Map("w1" -> 0, "w2" -> 0),
    upstreamAutoAg1' = Map("w1" -> 0, "w2" -> 0),
    upstreamAutoAg2' = Map("w1" -> 0, "w2" -> 0),
    upstreamOverride' = Map("w1" -> 0, "w2" -> 0),
    inflight' = Set(),
    lastOp' = { kind: "init", target: "", outcome: "" },
  }

  action dispatchAllowed(c: str): bool = {
    val ag = agentOf(c)
    val prio = priorityOf(c)
    val w = currentWindow
    val wc = winCalls.get(w)
    val ac = getAgentCalls(ag, w, ag1Calls, ag2Calls)
    all {
      AUTO_CALLS.contains(c),
      callStatus.get(c) == CNone,
      quotaAllowed(prio, wc, ac),
      winCalls' = winCalls.set(w, wc + 1),
      ag1Calls' = if (ag == "ag1") ag1Calls.set(w, ag1Calls.get(w) + 1) else ag1Calls,
      ag2Calls' = if (ag == "ag2") ag2Calls.set(w, ag2Calls.get(w) + 1) else ag2Calls,
      callStatus' = callStatus.set(c, CExecuting),
      callWindow' = callWindow.set(c, w),
      upstreamAutoTotal' = upstreamAutoTotal.set(w, upstreamAutoTotal.get(w) + 1),
      upstreamAutoNonP1' = if (prio != 1) upstreamAutoNonP1.set(w, upstreamAutoNonP1.get(w) + 1) else upstreamAutoNonP1,
      upstreamAutoAg1' = if (ag == "ag1") upstreamAutoAg1.set(w, upstreamAutoAg1.get(w) + 1) else upstreamAutoAg1,
      upstreamAutoAg2' = if (ag == "ag2") upstreamAutoAg2.set(w, upstreamAutoAg2.get(w) + 1) else upstreamAutoAg2,
      inflight' = inflight.union(Set(c)),
      lastOp' = { kind: "dispatch_allowed", target: c, outcome: "executing" },
      currentWindow' = currentWindow,
      upstreamOverride' = upstreamOverride,
    }
  }

  action dispatchDenied(c: str): bool = {
    val ag = agentOf(c)
    val prio = priorityOf(c)
    val w = currentWindow
    val wc = winCalls.get(w)
    val ac = getAgentCalls(ag, w, ag1Calls, ag2Calls)
    all {
      AUTO_CALLS.contains(c),
      callStatus.get(c) == CNone,
      not(quotaAllowed(prio, wc, ac)),
      lastOp' = { kind: "dispatch_denied", target: c, outcome: denyReason(prio, wc, ac) },
      currentWindow' = currentWindow,
      winCalls' = winCalls,
      ag1Calls' = ag1Calls,
      ag2Calls' = ag2Calls,
      callStatus' = callStatus,
      callWindow' = callWindow,
      upstreamAutoTotal' = upstreamAutoTotal,
      upstreamAutoNonP1' = upstreamAutoNonP1,
      upstreamAutoAg1' = upstreamAutoAg1,
      upstreamAutoAg2' = upstreamAutoAg2,
      upstreamOverride' = upstreamOverride,
      inflight' = inflight,
    }
  }

  action submitHeld(c: str): bool = all {
    isHeldCall(c),
    callStatus.get(c) == CNone,
    callStatus' = callStatus.set(c, CHeld),
    lastOp' = { kind: "submit_held", target: c, outcome: "held" },
    currentWindow' = currentWindow,
    winCalls' = winCalls,
    ag1Calls' = ag1Calls,
    ag2Calls' = ag2Calls,
    callWindow' = callWindow,
    upstreamAutoTotal' = upstreamAutoTotal,
    upstreamAutoNonP1' = upstreamAutoNonP1,
    upstreamAutoAg1' = upstreamAutoAg1,
    upstreamAutoAg2' = upstreamAutoAg2,
    upstreamOverride' = upstreamOverride,
    inflight' = inflight,
  }

  action founderApproveHeld(c: str): bool = {
    val ag = agentOf(c)
    val w = currentWindow
    all {
      isHeldCall(c),
      callStatus.get(c) == CHeld,
      winCalls' = winCalls.set(w, winCalls.get(w) + 1),
      ag1Calls' = if (ag == "ag1") ag1Calls.set(w, ag1Calls.get(w) + 1) else ag1Calls,
      ag2Calls' = if (ag == "ag2") ag2Calls.set(w, ag2Calls.get(w) + 1) else ag2Calls,
      callStatus' = callStatus.set(c, CExecuting),
      callWindow' = callWindow.set(c, w),
      upstreamOverride' = upstreamOverride.set(w, upstreamOverride.get(w) + 1),
      inflight' = inflight.union(Set(c)),
      lastOp' = { kind: "founder_approve_held", target: c, outcome: "executing" },
      currentWindow' = currentWindow,
      upstreamAutoTotal' = upstreamAutoTotal,
      upstreamAutoNonP1' = upstreamAutoNonP1,
      upstreamAutoAg1' = upstreamAutoAg1,
      upstreamAutoAg2' = upstreamAutoAg2,
    }
  }

  action founderRejectHeld(c: str): bool = all {
    isHeldCall(c),
    callStatus.get(c) == CHeld,
    callStatus' = callStatus.set(c, CCancelled),
    lastOp' = { kind: "founder_reject_held", target: c, outcome: "cancelled" },
    currentWindow' = currentWindow,
    winCalls' = winCalls,
    ag1Calls' = ag1Calls,
    ag2Calls' = ag2Calls,
    callWindow' = callWindow,
    upstreamAutoTotal' = upstreamAutoTotal,
    upstreamAutoNonP1' = upstreamAutoNonP1,
    upstreamAutoAg1' = upstreamAutoAg1,
    upstreamAutoAg2' = upstreamAutoAg2,
    upstreamOverride' = upstreamOverride,
    inflight' = inflight,
  }

  action idempotentRetry(c: str): bool = all {
    AUTO_CALLS.contains(c),
    callStatus.get(c) == CSucceeded or callStatus.get(c) == CFailed,
    lastOp' = { kind: "idempotent_retry", target: c, outcome: "deduplicated" },
    currentWindow' = currentWindow,
    winCalls' = winCalls,
    ag1Calls' = ag1Calls,
    ag2Calls' = ag2Calls,
    callStatus' = callStatus,
    callWindow' = callWindow,
    upstreamAutoTotal' = upstreamAutoTotal,
    upstreamAutoNonP1' = upstreamAutoNonP1,
    upstreamAutoAg1' = upstreamAutoAg1,
    upstreamAutoAg2' = upstreamAutoAg2,
    upstreamOverride' = upstreamOverride,
    inflight' = inflight,
  }

  action completeCall(c: str, ok: bool): bool = all {
    inflight.contains(c),
    callStatus.get(c) == CExecuting,
    callStatus' = callStatus.set(c, if (ok) CSucceeded else CFailed),
    inflight' = inflight.exclude(Set(c)),
    lastOp' = { kind: if (ok) "complete_success" else "complete_failure", target: c, outcome: if (ok) "succeeded" else "failed" },
    currentWindow' = currentWindow,
    winCalls' = winCalls,
    ag1Calls' = ag1Calls,
    ag2Calls' = ag2Calls,
    callWindow' = callWindow,
    upstreamAutoTotal' = upstreamAutoTotal,
    upstreamAutoNonP1' = upstreamAutoNonP1,
    upstreamAutoAg1' = upstreamAutoAg1,
    upstreamAutoAg2' = upstreamAutoAg2,
    upstreamOverride' = upstreamOverride,
  }

  action serverCrashRecover: bool = all {
    inflight.size() > 0,
    callStatus' = ALL_CALLS.mapBy(c => if (callStatus.get(c) == CExecuting) CUnknown else callStatus.get(c)),
    inflight' = Set(),
    lastOp' = { kind: "server_crash_recover", target: "", outcome: "" },
    currentWindow' = currentWindow,
    winCalls' = winCalls,
    ag1Calls' = ag1Calls,
    ag2Calls' = ag2Calls,
    callWindow' = callWindow,
    upstreamAutoTotal' = upstreamAutoTotal,
    upstreamAutoNonP1' = upstreamAutoNonP1,
    upstreamAutoAg1' = upstreamAutoAg1,
    upstreamAutoAg2' = upstreamAutoAg2,
    upstreamOverride' = upstreamOverride,
  }

  action windowRollover: bool = all {
    currentWindow == "w1",
    currentWindow' = "w2",
    lastOp' = { kind: "window_rollover", target: "", outcome: "w2" },
    winCalls' = winCalls,
    ag1Calls' = ag1Calls,
    ag2Calls' = ag2Calls,
    callStatus' = callStatus,
    callWindow' = callWindow,
    upstreamAutoTotal' = upstreamAutoTotal,
    upstreamAutoNonP1' = upstreamAutoNonP1,
    upstreamAutoAg1' = upstreamAutoAg1,
    upstreamAutoAg2' = upstreamAutoAg2,
    upstreamOverride' = upstreamOverride,
    inflight' = inflight,
  }

  action step = {
    nondet c = oneOf(ALL_CALLS)
    any {
      dispatchAllowed(c),
      dispatchDenied(c),
      submitHeld(c),
      founderApproveHeld(c),
      founderRejectHeld(c),
      idempotentRetry(c),
      completeCall(c, true),
      completeCall(c, false),
      serverCrashRecover,
      windowRollover,
    }
  }

  // ---- Deliberate Negative Mutant Steps (Anti-Gaming Gate) ----
  action buggyStarveP1(c: str): bool = {
    val ag = agentOf(c)
    val prio = priorityOf(c)
    val w = currentWindow
    val wc = winCalls.get(w)
    val ac = getAgentCalls(ag, w, ag1Calls, ag2Calls)
    all {
      AUTO_CALLS.contains(c),
      callStatus.get(c) == CNone,
      wc < MAX_CALLS_TOTAL,
      ac < PER_AGENT_MAX_CALLS,
      winCalls' = winCalls.set(w, wc + 1),
      ag1Calls' = if (ag == "ag1") ag1Calls.set(w, ag1Calls.get(w) + 1) else ag1Calls,
      ag2Calls' = if (ag == "ag2") ag2Calls.set(w, ag2Calls.get(w) + 1) else ag2Calls,
      callStatus' = callStatus.set(c, CExecuting),
      callWindow' = callWindow.set(c, w),
      upstreamAutoTotal' = upstreamAutoTotal.set(w, upstreamAutoTotal.get(w) + 1),
      upstreamAutoNonP1' = if (prio != 1) upstreamAutoNonP1.set(w, upstreamAutoNonP1.get(w) + 1) else upstreamAutoNonP1,
      upstreamAutoAg1' = if (ag == "ag1") upstreamAutoAg1.set(w, upstreamAutoAg1.get(w) + 1) else upstreamAutoAg1,
      upstreamAutoAg2' = if (ag == "ag2") upstreamAutoAg2.set(w, upstreamAutoAg2.get(w) + 1) else upstreamAutoAg2,
      inflight' = inflight.union(Set(c)),
      lastOp' = { kind: "buggy_starve_p1", target: c, outcome: "" },
      currentWindow' = currentWindow,
      upstreamOverride' = upstreamOverride,
    }
  }

  action mutantStarveP1Step = {
    nondet c = oneOf(AUTO_CALLS)
    any {
      buggyStarveP1(c),
      completeCall(c, true),
    }
  }

  action buggyExceedAgentCap(c: str): bool = {
    val ag = agentOf(c)
    val prio = priorityOf(c)
    val w = currentWindow
    val wc = winCalls.get(w)
    all {
      AUTO_CALLS.contains(c),
      callStatus.get(c) == CNone,
      wc < (if (prio == 1) MAX_CALLS_TOTAL else MAX_CALLS_TOTAL - P1_RESERVED_CALLS),
      winCalls' = winCalls.set(w, wc + 1),
      ag1Calls' = if (ag == "ag1") ag1Calls.set(w, ag1Calls.get(w) + 1) else ag1Calls,
      ag2Calls' = if (ag == "ag2") ag2Calls.set(w, ag2Calls.get(w) + 1) else ag2Calls,
      callStatus' = callStatus.set(c, CExecuting),
      callWindow' = callWindow.set(c, w),
      upstreamAutoTotal' = upstreamAutoTotal.set(w, upstreamAutoTotal.get(w) + 1),
      upstreamAutoNonP1' = if (prio != 1) upstreamAutoNonP1.set(w, upstreamAutoNonP1.get(w) + 1) else upstreamAutoNonP1,
      upstreamAutoAg1' = if (ag == "ag1") upstreamAutoAg1.set(w, upstreamAutoAg1.get(w) + 1) else upstreamAutoAg1,
      upstreamAutoAg2' = if (ag == "ag2") upstreamAutoAg2.set(w, upstreamAutoAg2.get(w) + 1) else upstreamAutoAg2,
      inflight' = inflight.union(Set(c)),
      lastOp' = { kind: "buggy_exceed_agent", target: c, outcome: "" },
      currentWindow' = currentWindow,
      upstreamOverride' = upstreamOverride,
    }
  }

  action mutantExceedAgentCapStep = {
    nondet c = oneOf(AUTO_CALLS)
    any {
      buggyExceedAgentCap(c),
      completeCall(c, true),
    }
  }

  action buggyRefundOnFailure(c: str): bool = {
    val ag = agentOf(c)
    val w = callWindow.get(c)
    all {
      inflight.contains(c),
      callStatus.get(c) == CExecuting,
      callStatus' = callStatus.set(c, CFailed),
      winCalls' = winCalls.set(w, winCalls.get(w) - 1),
      ag1Calls' = if (ag == "ag1") ag1Calls.set(w, ag1Calls.get(w) - 1) else ag1Calls,
      ag2Calls' = if (ag == "ag2") ag2Calls.set(w, ag2Calls.get(w) - 1) else ag2Calls,
      inflight' = inflight.exclude(Set(c)),
      lastOp' = { kind: "buggy_refund_failure", target: c, outcome: "" },
      currentWindow' = currentWindow,
      callWindow' = callWindow,
      upstreamAutoTotal' = upstreamAutoTotal,
      upstreamAutoNonP1' = upstreamAutoNonP1,
      upstreamAutoAg1' = upstreamAutoAg1,
      upstreamAutoAg2' = upstreamAutoAg2,
      upstreamOverride' = upstreamOverride,
    }
  }

  action mutantRefundOnFailureStep = {
    nondet c = oneOf(AUTO_CALLS)
    any {
      dispatchAllowed(c),
      buggyRefundOnFailure(c),
    }
  }

  // ---- Non-Negotiable Safety Invariants ----
  val allInvariants: bool = all {
    WINDOWS.forall(w => winCalls.get(w) == ag1Calls.get(w) + ag2Calls.get(w)),
    WINDOWS.forall(w => winCalls.get(w) == upstreamAutoTotal.get(w) + upstreamOverride.get(w)),
    WINDOWS.forall(w => upstreamAutoTotal.get(w) <= MAX_CALLS_TOTAL),
    WINDOWS.forall(w => upstreamAutoNonP1.get(w) <= MAX_CALLS_TOTAL - P1_RESERVED_CALLS),
    WINDOWS.forall(w => upstreamAutoAg1.get(w) <= PER_AGENT_MAX_CALLS),
    WINDOWS.forall(w => upstreamAutoAg2.get(w) <= PER_AGENT_MAX_CALLS),
    ALL_CALLS.forall(c => (callStatus.get(c) == CExecuting) == inflight.contains(c)),
    callStatus.get("h1") == CHeld implies callWindow.get("h1") == "none",
    callStatus.get("h1") == CCancelled implies callWindow.get("h1") == "none",
  }

  // ---- Milestone Reachability Observations ----
  val reachedP1ReservedDenial: bool =
    lastOp.kind == "dispatch_denied" and lastOp.outcome == "commons_reserved_for_p1"

  val reachedAgentCapDenial: bool =
    lastOp.kind == "dispatch_denied" and lastOp.outcome == "agent_rate_limit_exceeded"

  val reachedTotalCapDenial: bool =
    lastOp.kind == "dispatch_denied" and lastOp.outcome == "connector_rate_limit_exceeded"

  val reachedP1EmergencySlotUsed: bool =
    callStatus.get("c6") != CNone and winCalls.get(callWindow.get("c6")) >= MAX_CALLS_TOTAL

  val reachedRolloverRecovery: bool =
    currentWindow == "w2" and winCalls.get("w1") >= 3 and winCalls.get("w2") >= 1

  val reachedRetryUnderFullWindow: bool =
    lastOp.kind == "idempotent_retry" and winCalls.get(currentWindow) >= MAX_CALLS_TOTAL

  val reachedFailureNoRefund: bool =
    lastOp.kind == "complete_failure" and winCalls.get(currentWindow) >= 1

  val reachedCrashPreservesQuota: bool =
    lastOp.kind == "server_crash_recover" and winCalls.get(currentWindow) >= 1

  val reachedHeldOverrideAccounted: bool =
    callStatus.get("h1") == CSucceeded and upstreamOverride.get(callWindow.get("h1")) == 1

  val reachedHeldRejectedNoLeak: bool =
    callStatus.get("h1") == CCancelled and winCalls.get("w1") == 0 and winCalls.get("w2") == 0
}
