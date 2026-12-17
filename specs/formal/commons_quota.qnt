// Single-source Quint formal protocol model for Sourdough's Commons Quota & Anti-Bureaucracy:
// Shared connector rate-limit window, per-agent fairness, P1 emergency capacity reservation,
// anti-bureaucracy peer Work post hourly caps, audit_daily budget cap (pauses ONLY audit runs,
// never execute runs), window rollover, failure non-refund, founder override accounting, and
// retired agent rejection.
module commons_quota {
  type CallStatus = CNone | CHeld | CExecuting | CSucceeded | CFailed | CUnknown | CCancelled

  type State = {
    currentWindow: str,
    winCalls: str -> int,
    agCalls: str -> (str -> int),
    callStatus: str -> CallStatus,
    callWindow: str -> str,
    upstreamAutoTotal: str -> int,
    upstreamAutoNonP1: str -> int,
    upstreamAutoAg: str -> (str -> int),
    upstreamOverride: str -> int,
    peerPosts: str -> int,
    auditDailySpent: int,
    executeRunsAllowed: int,
    retiredAgents: Set[str],
    inflight: Set[str],
    tripped: Set[str],
    obs: Set[str],
    lastOp: { kind: str, target: str, outcome: str },
  }

  val AGENTS: Set[str] = Set("ag1", "ag2")
  val WINDOWS: Set[str] = Set("w1", "w2")
  val AUTO_CALLS: Set[str] = Set("c1", "c2", "c3", "c4", "c5", "c6")
  val ALL_CALLS: Set[str] = Set("c1", "c2", "c3", "c4", "c5", "c6", "h1")
  val MAX_CALLS_TOTAL: int = 4
  val PER_AGENT_MAX_CALLS: int = 2
  val P1_RESERVED_CALLS: int = 1
  val MAX_PEER_POSTS_PER_WINDOW: int = 2
  val AUDIT_DAILY_CAP: int = 2

  pure def agentOf(c: str): str = if (c == "c1" or c == "c2" or c == "c3") "ag1" else "ag2"
  pure def priorityOf(c: str): int = if (c == "c6") 1 else 2
  pure def isHeldCall(c: str): bool = c == "h1"

  pure def quotaAllowed(prio: int, wCalls: int, aCalls: int): bool = all {
    wCalls < MAX_CALLS_TOTAL,
    aCalls < PER_AGENT_MAX_CALLS,
    if (prio == 1) true else wCalls < (MAX_CALLS_TOTAL - P1_RESERVED_CALLS),
  }

  pure def denyReason(prio: int, wCalls: int, aCalls: int): str =
    if (wCalls >= MAX_CALLS_TOTAL) "connector_rate_limit_exceeded"
    else if (prio != 1 and wCalls >= (MAX_CALLS_TOTAL - P1_RESERVED_CALLS)) "commons_reserved_for_p1"
    else "agent_rate_limit_exceeded"

  var st: State

  action init = all {
    st' = {
      currentWindow: "w1",
      winCalls: Map("w1" -> 0, "w2" -> 0),
      agCalls: Map("ag1" -> Map("w1" -> 0, "w2" -> 0), "ag2" -> Map("w1" -> 0, "w2" -> 0)),
      callStatus: ALL_CALLS.mapBy(_ => CNone),
      callWindow: ALL_CALLS.mapBy(_ => "none"),
      upstreamAutoTotal: Map("w1" -> 0, "w2" -> 0),
      upstreamAutoNonP1: Map("w1" -> 0, "w2" -> 0),
      upstreamAutoAg: Map("ag1" -> Map("w1" -> 0, "w2" -> 0), "ag2" -> Map("w1" -> 0, "w2" -> 0)),
      upstreamOverride: Map("w1" -> 0, "w2" -> 0),
      peerPosts: Map("w1" -> 0, "w2" -> 0),
      auditDailySpent: 0,
      executeRunsAllowed: 0,
      retiredAgents: Set(),
      inflight: Set(),
      tripped: Set(),
      obs: Set(),
      lastOp: { kind: "init", target: "", outcome: "" },
    }
  }

  action dispatchAllowed(c: str): bool = {
    val ag = agentOf(c)
    val prio = priorityOf(c)
    val w = st.currentWindow
    val wc = st.winCalls.get(w)
    val ac = st.agCalls.get(ag).get(w)
    val nextWc = wc + 1
    val usedP1 = prio == 1 and nextWc >= MAX_CALLS_TOTAL
    val rolloverOk = w == "w2" and st.winCalls.get("w1") >= 3
    val addObs =
      (if (usedP1) Set("p1_used") else Set())
      .union(if (rolloverOk) Set("rollover_ok") else Set())
    all {
      AUTO_CALLS.contains(c),
      not(st.retiredAgents.contains(ag)),
      st.callStatus.get(c) == CNone,
      quotaAllowed(prio, wc, ac),
      st' = {
        ...st,
        winCalls: st.winCalls.set(w, nextWc),
        agCalls: st.agCalls.set(ag, st.agCalls.get(ag).set(w, ac + 1)),
        callStatus: st.callStatus.set(c, CExecuting),
        callWindow: st.callWindow.set(c, w),
        upstreamAutoTotal: st.upstreamAutoTotal.set(w, st.upstreamAutoTotal.get(w) + 1),
        upstreamAutoNonP1: if (prio != 1) st.upstreamAutoNonP1.set(w, st.upstreamAutoNonP1.get(w) + 1) else st.upstreamAutoNonP1,
        upstreamAutoAg: st.upstreamAutoAg.set(ag, st.upstreamAutoAg.get(ag).set(w, st.upstreamAutoAg.get(ag).get(w) + 1)),
        inflight: st.inflight.union(Set(c)),
        obs: st.obs.union(addObs),
        lastOp: { kind: "dispatch_allowed", target: c, outcome: "executing" },
      },
    }
  }

  action dispatchDenied(c: str): bool = {
    val ag = agentOf(c)
    val prio = priorityOf(c)
    val w = st.currentWindow
    val wc = st.winCalls.get(w)
    val ac = st.agCalls.get(ag).get(w)
    val reason = denyReason(prio, wc, ac)
    all {
      AUTO_CALLS.contains(c),
      st.callStatus.get(c) == CNone,
      not(quotaAllowed(prio, wc, ac)),
      st' = { ...st, obs: st.obs.union(Set(reason)), lastOp: { kind: "dispatch_denied", target: c, outcome: reason } },
    }
  }

  action submitHeld(c: str): bool = all {
    isHeldCall(c),
    st.callStatus.get(c) == CNone,
    st' = { ...st, callStatus: st.callStatus.set(c, CHeld), lastOp: { kind: "submit_held", target: c, outcome: "held" } },
  }

  action founderApproveHeld(c: str): bool = {
    val ag = agentOf(c)
    val w = st.currentWindow
    all {
      isHeldCall(c),
      st.callStatus.get(c) == CHeld,
      st' = {
        ...st,
        winCalls: st.winCalls.set(w, st.winCalls.get(w) + 1),
        agCalls: st.agCalls.set(ag, st.agCalls.get(ag).set(w, st.agCalls.get(ag).get(w) + 1)),
        callStatus: st.callStatus.set(c, CExecuting),
        callWindow: st.callWindow.set(c, w),
        upstreamOverride: st.upstreamOverride.set(w, st.upstreamOverride.get(w) + 1),
        inflight: st.inflight.union(Set(c)),
        obs: st.obs.union(Set("held_override")),
        lastOp: { kind: "founder_approve_held", target: c, outcome: "executing" },
      },
    }
  }

  action founderRejectHeld(c: str): bool = all {
    isHeldCall(c),
    st.callStatus.get(c) == CHeld,
    st' = { ...st, callStatus: st.callStatus.set(c, CCancelled), obs: st.obs.union(Set("held_rejected")),
            lastOp: { kind: "founder_reject_held", target: c, outcome: "cancelled" } },
  }

  action idempotentRetry(c: str): bool = all {
    AUTO_CALLS.contains(c),
    st.callStatus.get(c) == CSucceeded or st.callStatus.get(c) == CFailed,
    st' = {
      ...st,
      obs: if (st.winCalls.get(st.currentWindow) >= MAX_CALLS_TOTAL) st.obs.union(Set("retry_full_win")) else st.obs,
      lastOp: { kind: "idempotent_retry", target: c, outcome: "deduplicated" },
    },
  }

  action completeCall(c: str, ok: bool): bool = all {
    st.inflight.contains(c),
    st.callStatus.get(c) == CExecuting,
    st' = {
      ...st,
      callStatus: st.callStatus.set(c, if (ok) CSucceeded else CFailed),
      inflight: st.inflight.exclude(Set(c)),
      obs: if (not(ok) and st.winCalls.get(st.currentWindow) >= 1) st.obs.union(Set("failure_no_refund")) else st.obs,
      lastOp: { kind: if (ok) "complete_success" else "complete_failure", target: c, outcome: if (ok) "succeeded" else "failed" },
    },
  }

  // Anti-bureaucracy peer Work post quota (ag1 -> ag2)
  action peerPostAllowed: bool = {
    val w = st.currentWindow
    all {
      not(st.retiredAgents.contains("ag1")),
      st.peerPosts.get(w) < MAX_PEER_POSTS_PER_WINDOW,
      st' = { ...st, peerPosts: st.peerPosts.set(w, st.peerPosts.get(w) + 1),
              lastOp: { kind: "peer_post", target: "ag2", outcome: "allowed" } },
    }
  }

  action peerPostRateLimited: bool = all {
    st.peerPosts.get(st.currentWindow) >= MAX_PEER_POSTS_PER_WINDOW,
    st' = { ...st, obs: st.obs.union(Set("peer_post_capped")),
            lastOp: { kind: "peer_post_denied", target: "ag2", outcome: "rate_limited" } },
  }

  // audit_daily cap pauses ONLY audit runs while execute runs continue unblocked!
  action spendAuditBudget: bool = all {
    st.auditDailySpent < AUDIT_DAILY_CAP,
    st' = { ...st, auditDailySpent: st.auditDailySpent + 1, lastOp: { kind: "audit_spend", target: "audit", outcome: "" } },
  }

  action runExecuteWhileAuditCapped: bool = all {
    st.auditDailySpent >= AUDIT_DAILY_CAP,
    st.executeRunsAllowed < 2,
    st' = { ...st, executeRunsAllowed: st.executeRunsAllowed + 1, obs: st.obs.union(Set("execute_ok_audit_capped")),
            lastOp: { kind: "execute_under_audit_cap", target: "execute", outcome: "allowed" } },
  }

  action retireAgent(a: str): bool = all {
    not(st.retiredAgents.contains(a)),
    st' = { ...st, retiredAgents: st.retiredAgents.union(Set(a)), obs: st.obs.union(Set("agent_retired")),
            lastOp: { kind: "retire_agent", target: a, outcome: "retired" } },
  }

  action serverCrashRecover: bool = all {
    st.inflight.size() > 0,
    st' = {
      ...st,
      callStatus: ALL_CALLS.mapBy(c => if (st.callStatus.get(c) == CExecuting) CUnknown else st.callStatus.get(c)),
      inflight: Set(),
      obs: if (st.winCalls.get(st.currentWindow) >= 1) st.obs.union(Set("crash_preserves_quota")) else st.obs,
      lastOp: { kind: "server_crash_recover", target: "", outcome: "" },
    },
  }

  action windowRollover: bool = all {
    st.currentWindow == "w1",
    st' = { ...st, currentWindow: "w2", lastOp: { kind: "window_rollover", target: "", outcome: "w2" } },
  }

  action step = any {
    { nondet c = oneOf(ALL_CALLS); dispatchAllowed(c) },
    { nondet c = oneOf(ALL_CALLS); dispatchDenied(c) },
    { nondet c = oneOf(ALL_CALLS); submitHeld(c) },
    { nondet c = oneOf(ALL_CALLS); founderApproveHeld(c) },
    { nondet c = oneOf(ALL_CALLS); founderRejectHeld(c) },
    { nondet c = oneOf(ALL_CALLS); idempotentRetry(c) },
    { nondet c = oneOf(ALL_CALLS); nondet ok = oneOf(Set(true, false)); completeCall(c, ok) },
    peerPostAllowed,
    peerPostRateLimited,
    spendAuditBudget,
    runExecuteWhileAuditCapped,
    { nondet a = oneOf(AGENTS); retireAgent(a) },
    serverCrashRecover,
    windowRollover,
  }

  // ---- Deliberate Negative Mutant Steps (Anti-Gaming Gate) ----
  action mutantStarveP1Step = any {
    {
      nondet c = oneOf(AUTO_CALLS)
      val ag = agentOf(c)
      val prio = priorityOf(c)
      val w = st.currentWindow
      val wc = st.winCalls.get(w)
      val ac = st.agCalls.get(ag).get(w)
      all {
        st.callStatus.get(c) == CNone, wc < MAX_CALLS_TOTAL, ac < PER_AGENT_MAX_CALLS,
        st' = {
          ...st,
          winCalls: st.winCalls.set(w, wc + 1),
          agCalls: st.agCalls.set(ag, st.agCalls.get(ag).set(w, ac + 1)),
          callStatus: st.callStatus.set(c, CExecuting),
          callWindow: st.callWindow.set(c, w),
          upstreamAutoTotal: st.upstreamAutoTotal.set(w, st.upstreamAutoTotal.get(w) + 1),
          upstreamAutoNonP1: if (prio != 1) st.upstreamAutoNonP1.set(w, st.upstreamAutoNonP1.get(w) + 1) else st.upstreamAutoNonP1,
          upstreamAutoAg: st.upstreamAutoAg.set(ag, st.upstreamAutoAg.get(ag).set(w, st.upstreamAutoAg.get(ag).get(w) + 1)),
          inflight: st.inflight.union(Set(c)),
        },
      }
    },
    { nondet c = oneOf(AUTO_CALLS); completeCall(c, true) },
  }

  action mutantExceedAgentCapStep = any {
    {
      nondet c = oneOf(AUTO_CALLS)
      val ag = agentOf(c)
      val prio = priorityOf(c)
      val w = st.currentWindow
      val wc = st.winCalls.get(w)
      val ac = st.agCalls.get(ag).get(w)
      all {
        st.callStatus.get(c) == CNone, wc < (if (prio == 1) MAX_CALLS_TOTAL else MAX_CALLS_TOTAL - P1_RESERVED_CALLS),
        st' = {
          ...st,
          winCalls: st.winCalls.set(w, wc + 1),
          agCalls: st.agCalls.set(ag, st.agCalls.get(ag).set(w, ac + 1)),
          callStatus: st.callStatus.set(c, CExecuting),
          callWindow: st.callWindow.set(c, w),
          upstreamAutoTotal: st.upstreamAutoTotal.set(w, st.upstreamAutoTotal.get(w) + 1),
          upstreamAutoNonP1: if (prio != 1) st.upstreamAutoNonP1.set(w, st.upstreamAutoNonP1.get(w) + 1) else st.upstreamAutoNonP1,
          upstreamAutoAg: st.upstreamAutoAg.set(ag, st.upstreamAutoAg.get(ag).set(w, st.upstreamAutoAg.get(ag).get(w) + 1)),
          inflight: st.inflight.union(Set(c)),
        },
      }
    },
    { nondet c = oneOf(AUTO_CALLS); completeCall(c, true) },
  }

  action mutantRefundOnFailureStep = any {
    { nondet c = oneOf(AUTO_CALLS); dispatchAllowed(c) },
    {
      nondet c = oneOf(AUTO_CALLS)
      val ag = agentOf(c)
      val w = st.callWindow.get(c)
      all {
        st.inflight.contains(c), st.callStatus.get(c) == CExecuting,
        st' = {
          ...st,
          callStatus: st.callStatus.set(c, CFailed),
          winCalls: st.winCalls.set(w, st.winCalls.get(w) - 1),
          agCalls: st.agCalls.set(ag, st.agCalls.get(ag).set(w, st.agCalls.get(ag).get(w) - 1)),
          inflight: st.inflight.exclude(Set(c)),
        },
      }
    },
  }

  action mutantPeerPostBureaucracyStormStep = any {
    peerPostAllowed,
    all {
      st.peerPosts.get(st.currentWindow) >= MAX_PEER_POSTS_PER_WINDOW,
      st' = { ...st, peerPosts: st.peerPosts.set(st.currentWindow, st.peerPosts.get(st.currentWindow) + 1) },
    },
  }

  // ---- Non-Negotiable Safety Invariants ----
  val allInvariants: bool = all {
    st.tripped.size() == 0,
    WINDOWS.forall(w => st.winCalls.get(w) == st.agCalls.get("ag1").get(w) + st.agCalls.get("ag2").get(w)),
    WINDOWS.forall(w => st.winCalls.get(w) == st.upstreamAutoTotal.get(w) + st.upstreamOverride.get(w)),
    WINDOWS.forall(w => st.upstreamAutoTotal.get(w) <= MAX_CALLS_TOTAL),
    WINDOWS.forall(w => st.upstreamAutoNonP1.get(w) <= MAX_CALLS_TOTAL - P1_RESERVED_CALLS),
    WINDOWS.forall(w => st.upstreamAutoAg.get("ag1").get(w) <= PER_AGENT_MAX_CALLS),
    WINDOWS.forall(w => st.upstreamAutoAg.get("ag2").get(w) <= PER_AGENT_MAX_CALLS),
    WINDOWS.forall(w => st.peerPosts.get(w) <= MAX_PEER_POSTS_PER_WINDOW),
    st.auditDailySpent <= AUDIT_DAILY_CAP,
    ALL_CALLS.forall(c => (st.callStatus.get(c) == CExecuting) == st.inflight.contains(c)),
    st.callStatus.get("h1") == CHeld implies st.callWindow.get("h1") == "none",
    st.callStatus.get("h1") == CCancelled implies st.callWindow.get("h1") == "none",
  }

  // ---- Milestone Reachability Observations ----
  val reachedP1ReservedDenial: bool = st.obs.contains("commons_reserved_for_p1")
  val reachedAgentCapDenial: bool = st.obs.contains("agent_rate_limit_exceeded")
  val reachedTotalCapDenial: bool = st.obs.contains("connector_rate_limit_exceeded")
  val reachedP1EmergencySlotUsed: bool = st.obs.contains("p1_used")
  val reachedRolloverRecovery: bool = st.obs.contains("rollover_ok")
  val reachedRetryUnderFullWindow: bool = st.obs.contains("retry_full_win")
  val reachedFailureNoRefund: bool = st.obs.contains("failure_no_refund")
  val reachedCrashPreservesQuota: bool = st.obs.contains("crash_preserves_quota")
  val reachedHeldOverrideAccounted: bool = st.obs.contains("held_override")
  val reachedHeldRejectedNoLeak: bool = st.obs.contains("held_rejected")
  val reachedPeerPostRateLimited: bool = st.obs.contains("peer_post_capped")
  val reachedExecuteContinuesUnderAuditCap: bool = st.obs.contains("execute_ok_audit_capped")
  val reachedAgentRetired: bool = st.obs.contains("agent_retired")
}
