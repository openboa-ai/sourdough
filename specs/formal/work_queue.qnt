// Single-source Quint formal protocol model for Sourdough's Unified Work Queue:
// Partitioned Priority Scheduler, 4-Step Signal Routing, Signal-Before-Wait,
// Open Board Claiming, Dynamic Owned-Path Disjointness, Dependencies, Lease Recovery,
// and 0ms Company Pause.
module work_queue {
  type WorkStatus =
    | WNone | WOpen | WQueued | WRunning | WWaiting
    | WBlocked | WDone | WNoOp | WFailed | WCancelled

  type State = {
    companyStatus: str,
    workStatus: str -> WorkStatus,
    owner: str -> str,
    workPath: str -> str,
    agedToP2: str -> bool,
    depOfW2: str,
    w1ActionSent: bool,
    w1WaitingSignal: bool,
    signalCount: int,
    seenExternalEventIds: Set[str],
    rejectedSignalAudits: int,
    triggerFailures: int,
    triggerTripped: bool,
    treeSpend: int,
    w1SeenSignal: int,
    w1LatestSeq: int,
    activeRuns: Set[str],
    tripped: Set[str],
    obs: Set[str],
    lastOp: { kind: str, target: str, actor: str },
  }

  val WORKS: Set[str] = Set("w1", "w2", "w3")
  val AGENTS: Set[str] = Set("a1", "a2")
  val PATHS: Set[str] = Set("f1", "f2", "f3")
  val AUTHENTIC_EVENTS: Set[str] = Set("ev1", "ev2")
  val MAX_CONCURRENT: int = 2
  val P1_RESERVED: int = 1
  val MAX_PER_AGENT: int = 2

  pure def priorityOf(w: str): int = if (w == "w1") 1 else if (w == "w2") 2 else 3
  pure def partitionOf(w: str): str = if (w == "w2") "p2" else "p1"
  pure def isActive(s: WorkStatus): bool =
    s == WOpen or s == WQueued or s == WRunning or s == WWaiting or s == WBlocked

  pure def runningCount(ws: str -> WorkStatus): int =
    WORKS.fold(0, (acc, w) => if (ws.get(w) == WRunning) acc + 1 else acc)

  pure def runningByAgent(ws: str -> WorkStatus, own: str -> str, a: str): int =
    WORKS.fold(0, (acc, w) => if (ws.get(w) == WRunning and own.get(w) == a) acc + 1 else acc)

  pure def partitionBusy(ws: str -> WorkStatus, p: str): bool =
    WORKS.exists(w => ws.get(w) == WRunning and partitionOf(w) == p)

  pure def pathTaken(ws: str -> WorkStatus, wp: str -> str, w: str, path: str): bool =
    WORKS.exists(other => other != w and isActive(ws.get(other)) and wp.get(other) == path)

  pure def depSatisfied(ws: str -> WorkStatus, dep: str, w: str): bool =
    if (w != "w2" or dep == "none") true else (ws.get(dep) == WDone or ws.get(dep) == WNoOp)

  var st: State

  action init = all {
    st' = {
      companyStatus: "active",
      workStatus: Map("w1" -> WNone, "w2" -> WNone, "w3" -> WNone),
      owner: Map("w1" -> "none", "w2" -> "none", "w3" -> "none"),
      workPath: Map("w1" -> "none", "w2" -> "none", "w3" -> "none"),
      agedToP2: Map("w1" -> false, "w2" -> false, "w3" -> false),
      depOfW2: "none",
      w1ActionSent: false,
      w1WaitingSignal: false,
      signalCount: 0,
      seenExternalEventIds: Set(),
      rejectedSignalAudits: 0,
      triggerFailures: 0,
      triggerTripped: false,
      treeSpend: 0,
      w1SeenSignal: 0,
      w1LatestSeq: 0,
      activeRuns: Set(),
      tripped: Set(),
      obs: Set(),
      lastOp: { kind: "init", target: "", actor: "" },
    }
  }

  action postOpenWork(w: str, path: str): bool = all {
    st.companyStatus == "active",
    st.workStatus.get(w) == WNone,
    not(pathTaken(st.workStatus, st.workPath, w, path)),
    st' = {
      ...st,
      workStatus: st.workStatus.set(w, WOpen),
      owner: st.owner.set(w, "none"),
      workPath: st.workPath.set(w, path),
      lastOp: { kind: "post_open", target: w, actor: "system" },
    },
  }

  action enqueueAssignedWork(w: str, a: str, path: str): bool = all {
    st.companyStatus == "active",
    st.workStatus.get(w) == WNone,
    not(pathTaken(st.workStatus, st.workPath, w, path)),
    st' = {
      ...st,
      workStatus: st.workStatus.set(w, WQueued),
      owner: st.owner.set(w, a),
      workPath: st.workPath.set(w, path),
      lastOp: { kind: "enqueue_assigned", target: w, actor: a },
    },
  }

  action claimOpenWork(w: str, a: str): bool = all {
    st.companyStatus == "active",
    st.workStatus.get(w) == WOpen,
    st.owner.get(w) == "none",
    st' = {
      ...st,
      workStatus: st.workStatus.set(w, WQueued),
      owner: st.owner.set(w, a),
      obs: st.obs.union(Set("open_claimed")),
      lastOp: { kind: "claim_open", target: w, actor: a },
    },
  }

  action ageLowPriorityWork: bool = all {
    st.workStatus.get("w3") == WQueued,
    not(st.agedToP2.get("w3")),
    st' = { ...st, agedToP2: st.agedToP2.set("w3", true), lastOp: { kind: "age_work", target: "w3", actor: "system" } },
  }

  action dispatchWork(w: str): bool = {
    val a = st.owner.get(w)
    val rTotal = runningCount(st.workStatus)
    val isP1 = priorityOf(w) == 1
    val allowedSlots = if (isP1) MAX_CONCURRENT else (MAX_CONCURRENT - P1_RESERVED)
    val nextWs = st.workStatus.set(w, WRunning)
    val addObs =
      (if (runningByAgent(nextWs, st.owner, a) >= 2) Set("same_agent_parallel") else Set())
      .union(if (isP1 and rTotal >= (MAX_CONCURRENT - P1_RESERVED)) Set("p1_used_reserve") else Set())
    all {
      st.companyStatus == "active",
      st.workStatus.get(w) == WQueued,
      a != "none",
      depSatisfied(st.workStatus, st.depOfW2, w),
      not(partitionBusy(st.workStatus, partitionOf(w))),
      rTotal < allowedSlots,
      runningByAgent(st.workStatus, st.owner, a) < MAX_PER_AGENT,
      st' = {
        ...st,
        workStatus: nextWs,
        activeRuns: st.activeRuns.union(Set(w)),
        obs: st.obs.union(addObs),
        lastOp: { kind: "dispatch", target: w, actor: a },
      },
    }
  }

  action observeP1ReserveBlock(w: str): bool = all {
    st.companyStatus == "active",
    st.workStatus.get(w) == WQueued,
    priorityOf(w) > 1,
    runningCount(st.workStatus) >= (MAX_CONCURRENT - P1_RESERVED),
    runningCount(st.workStatus) < MAX_CONCURRENT,
    not(partitionBusy(st.workStatus, partitionOf(w))),
    st' = { ...st, obs: st.obs.union(Set("p1_blocked_low")), lastOp: { kind: "p1_reserve_block", target: w, actor: "system" } },
  }

  action w1SendOutboundAction: bool = all {
    st.companyStatus == "active",
    st.workStatus.get("w1") == WRunning,
    not(st.w1ActionSent),
    st' = {
      ...st,
      w1ActionSent: true,
      w1SeenSignal: st.signalCount,
      lastOp: { kind: "outbound_action", target: "w1", actor: st.owner.get("w1") },
    },
  }

  action arriveExternalSignal: bool = {
    val waking = st.workStatus.get("w1") == WWaiting and st.w1WaitingSignal
    val evId = if (st.signalCount == 0) "ev1" else "ev2"
    all {
      st.w1ActionSent,
      st.signalCount < 2,
      not(st.seenExternalEventIds.contains(evId)),
      st' = {
        ...st,
        signalCount: st.signalCount + 1,
        seenExternalEventIds: st.seenExternalEventIds.union(Set(evId)),
        w1LatestSeq: st.w1LatestSeq + 1,
        workStatus: if (waking) st.workStatus.set("w1", WQueued) else st.workStatus,
        w1WaitingSignal: if (waking) false else st.w1WaitingSignal,
        w1SeenSignal: if (waking) st.signalCount + 1 else st.w1SeenSignal,
        obs: if (waking) st.obs.union(Set("async_signal_wake")) else st.obs,
        lastOp: { kind: "signal_arrive", target: "w1", actor: "external" },
      },
    }
  }

  // Idempotent duplicate webhook delivery drops cleanly at $0 without advancing signalCount
  action dropDuplicateExternalSignal: bool = all {
    st.seenExternalEventIds.contains("ev1"),
    st' = { ...st, obs: st.obs.union(Set("signal_dedup_dropped")),
            lastOp: { kind: "signal_dedup_drop", target: "ev1", actor: "external" } },
  }

  // Raw-body HMAC-SHA256 + +-5m replay window rejects forged/expired webhooks with zero state mutation
  action rejectForgedOrExpiredSignal: bool = all {
    st.rejectedSignalAudits < 2,
    st' = {
      ...st,
      rejectedSignalAudits: st.rejectedSignalAudits + 1,
      obs: st.obs.union(Set("forged_signal_rejected")),
      lastOp: { kind: "signal_hmac_reject", target: "ev_forged", actor: "external" },
    },
  }

  // Trigger precheck: exit 1 skips quietly; exit >= 2 / timeout trips circuit breaker at 2
  action triggerPrecheckOutcome(code: int): bool = {
    val nextFails = if (code == 1) st.triggerFailures else st.triggerFailures + 1
    val trips = code >= 2 and nextFails >= 2
    all {
      st.companyStatus == "active",
      not(st.triggerTripped),
      st' = {
        ...st,
        triggerFailures: nextFails,
        triggerTripped: trips,
        obs: st.obs.union(if (code == 1) Set("precheck_quiet_skip") else if (trips) Set("trigger_circuit_tripped") else Set()),
        lastOp: { kind: "trigger_precheck", target: "trg1", actor: "system" },
      },
    }
  }

  // Tree cost envelope enforcement (max_tree_cost_micros = 2)
  action accrueTreeCost: bool = all {
    st.workStatus.get("w2") == WRunning,
    st.treeSpend < 2,
    st' = { ...st, treeSpend: st.treeSpend + 1, lastOp: { kind: "accrue_tree_cost", target: "w2", actor: "system" } },
  }

  action denySpawnOverTreeBudget: bool = all {
    st.workStatus.get("w2") == WRunning,
    st.treeSpend >= 2,
    st' = { ...st, obs: st.obs.union(Set("tree_budget_capped")), lastOp: { kind: "deny_tree_budget", target: "w2", actor: "system" } },
  }

  action w1CallWaitForSignal: bool = {
    val alreadyArrived = st.signalCount > st.w1SeenSignal
    all {
      st.companyStatus == "active",
      st.workStatus.get("w1") == WRunning,
      st.w1ActionSent,
      st' = {
        ...st,
        workStatus: if (alreadyArrived) st.workStatus else st.workStatus.set("w1", WWaiting),
        activeRuns: if (alreadyArrived) st.activeRuns else st.activeRuns.exclude(Set("w1")),
        w1WaitingSignal: not(alreadyArrived),
        w1SeenSignal: st.signalCount,
        obs: if (alreadyArrived) st.obs.union(Set("signal_before_wait")) else st.obs,
        lastOp: { kind: if (alreadyArrived) "wait_signal_arrived" else "wait_signal_sleep", target: "w1", actor: st.owner.get("w1") },
      },
    }
  }

  action w1WaitDeadlineExpires: bool = all {
    st.companyStatus == "active",
    st.workStatus.get("w1") == WWaiting,
    st.w1WaitingSignal,
    st' = {
      ...st,
      workStatus: st.workStatus.set("w1", WQueued),
      w1WaitingSignal: false,
      obs: st.obs.union(Set("wait_deadline_wake")),
      lastOp: { kind: "wait_deadline_expire", target: "w1", actor: "system" },
    },
  }

  action w2SpawnDepAndWait(path: str): bool = all {
    st.companyStatus == "active",
    st.workStatus.get("w2") == WRunning,
    st.workStatus.get("w3") == WNone,
    not(pathTaken(st.workStatus, st.workPath, "w3", path)),
    st.depOfW2 == "none",
    st' = {
      ...st,
      depOfW2: "w3",
      workStatus: st.workStatus.set("w3", WOpen).set("w2", WWaiting),
      owner: st.owner.set("w3", "none"),
      workPath: st.workPath.set("w3", path),
      activeRuns: st.activeRuns.exclude(Set("w2")),
      lastOp: { kind: "post_dep_and_wait", target: "w2", actor: st.owner.get("w2") },
    },
  }

  action finishRunningWork(w: str): bool = {
    nondet term = oneOf(Set(WDone, WNoOp, WFailed))
    val wakesW2 = (w == "w3" and st.depOfW2 == "w3" and st.workStatus.get("w2") == WWaiting)
    val baseWs = st.workStatus.set(w, term)
    all {
      st.companyStatus == "active",
      st.workStatus.get(w) == WRunning,
      st' = {
        ...st,
        workStatus: if (wakesW2) baseWs.set("w2", WQueued) else baseWs,
        depOfW2: if (wakesW2 and term == WFailed) "none" else st.depOfW2,
        activeRuns: st.activeRuns.exclude(Set(w)),
        obs: if (wakesW2 and term == WFailed) st.obs.union(Set("dep_failure_wake")) else st.obs,
        lastOp: { kind: "finish_work", target: w, actor: st.owner.get(w) },
      },
    }
  }

  action cancelW2Cascade: bool = {
    val cascadeW3 = st.depOfW2 == "w3" and isActive(st.workStatus.get("w3"))
    val ws1 = st.workStatus.set("w2", WCancelled)
    all {
      isActive(st.workStatus.get("w2")),
      st' = {
        ...st,
        workStatus: if (cascadeW3) ws1.set("w3", WCancelled) else ws1,
        activeRuns: st.activeRuns.exclude(if (cascadeW3) Set("w2", "w3") else Set("w2")),
        obs: if (cascadeW3) st.obs.union(Set("cascading_cancel")) else st.obs,
        lastOp: { kind: "cancel_cascade", target: "w2", actor: "founder" },
      },
    }
  }

  action pauseCompany: bool = all {
    st.companyStatus == "active",
    st' = {
      ...st,
      companyStatus: "paused",
      workStatus: WORKS.mapBy(w => if (st.workStatus.get(w) == WRunning) WQueued else st.workStatus.get(w)),
      activeRuns: Set(),
      lastOp: { kind: "pause_company", target: "", actor: "founder" },
    },
  }

  action resumeCompany: bool = all {
    st.companyStatus == "paused",
    st' = { ...st, companyStatus: "active", lastOp: { kind: "resume_company", target: "", actor: "founder" } },
  }

  action crashAndRecoverLeases: bool = all {
    st.activeRuns.size() > 0,
    st' = {
      ...st,
      workStatus: WORKS.mapBy(w => if (st.workStatus.get(w) == WRunning) WQueued else st.workStatus.get(w)),
      activeRuns: Set(),
      obs: st.obs.union(Set("lease_recovered")),
      lastOp: { kind: "crash_recover_leases", target: "", actor: "system" },
    },
  }

  action step = any {
    { nondet w = oneOf(WORKS); nondet path = oneOf(PATHS); postOpenWork(w, path) },
    { nondet w = oneOf(WORKS); nondet a = oneOf(AGENTS); nondet path = oneOf(PATHS); enqueueAssignedWork(w, a, path) },
    { nondet w = oneOf(WORKS); nondet a = oneOf(AGENTS); claimOpenWork(w, a) },
    ageLowPriorityWork,
    { nondet w = oneOf(WORKS); dispatchWork(w) },
    { nondet w = oneOf(WORKS); observeP1ReserveBlock(w) },
    w1SendOutboundAction,
    arriveExternalSignal,
    dropDuplicateExternalSignal,
    rejectForgedOrExpiredSignal,
    { nondet code = oneOf(Set(1, 2)); triggerPrecheckOutcome(code) },
    accrueTreeCost,
    denySpawnOverTreeBudget,
    w1CallWaitForSignal,
    w1WaitDeadlineExpires,
    { nondet path = oneOf(PATHS); w2SpawnDepAndWait(path) },
    { nondet w = oneOf(WORKS); finishRunningWork(w) },
    cancelW2Cascade,
    pauseCompany,
    resumeCompany,
    crashAndRecoverLeases,
  }

  // ---- Deliberate Negative Mutant Steps (Anti-Gaming Gate) ----
  action mutantDoublePartitionRunStep = any {
    { nondet w = oneOf(Set("w1", "w3")); nondet a = oneOf(AGENTS); nondet path = oneOf(PATHS); enqueueAssignedWork(w, a, path) },
    dispatchWork("w1"),
    all {
      st.companyStatus == "active", st.workStatus.get("w1") == WRunning, st.workStatus.get("w3") == WQueued,
      st.owner.get("w3") != "none", runningCount(st.workStatus) < MAX_CONCURRENT,
      st' = { ...st, workStatus: st.workStatus.set("w3", WRunning), activeRuns: st.activeRuns.union(Set("w3")) },
    },
  }

  action mutantLostSignalBeforeWaitStep = any {
    enqueueAssignedWork("w1", "a1", "f1"),
    dispatchWork("w1"),
    w1SendOutboundAction,
    arriveExternalSignal,
    all {
      st.companyStatus == "active", st.workStatus.get("w1") == WRunning, st.w1ActionSent, st.signalCount > st.w1SeenSignal,
      st' = { ...st, workStatus: st.workStatus.set("w1", WWaiting), activeRuns: st.activeRuns.exclude(Set("w1")),
              w1WaitingSignal: true, tripped: st.tripped.union(Set("lost_signal")) },
    },
  }

  action mutantStarveP1ReserveStep = any {
    { nondet w = oneOf(Set("w2", "w3")); nondet a = oneOf(AGENTS); nondet path = oneOf(PATHS); enqueueAssignedWork(w, a, path) },
    { nondet w = oneOf(Set("w2", "w3")); dispatchWork(w) },
    {
      nondet w = oneOf(Set("w2", "w3"))
      all {
        st.companyStatus == "active", st.workStatus.get(w) == WQueued, st.owner.get(w) != "none",
        not(partitionBusy(st.workStatus, partitionOf(w))),
        runningCount(st.workStatus) >= (MAX_CONCURRENT - P1_RESERVED), runningCount(st.workStatus) < MAX_CONCURRENT,
        st' = { ...st, workStatus: st.workStatus.set(w, WRunning), activeRuns: st.activeRuns.union(Set(w)),
                tripped: st.tripped.union(Set("p1_reserve")) },
      }
    },
  }

  action mutantDoubleOpenClaimStep = any {
    postOpenWork("w2", "f2"),
    { nondet a = oneOf(AGENTS); claimOpenWork("w2", a) },
    {
      nondet a = oneOf(AGENTS)
      all {
        st.companyStatus == "active", st.workStatus.get("w2") == WQueued,
        st.owner.get("w2") != "none", st.owner.get("w2") != a,
        st' = { ...st, owner: st.owner.set("w2", a), tripped: st.tripped.union(Set("claim_overwrite")) },
      }
    },
  }

  action mutantOverlappingPathsStep = any {
    { nondet w = oneOf(Set("w1", "w2")); nondet a = oneOf(AGENTS); enqueueAssignedWork(w, a, "f1") },
    {
      nondet w = oneOf(Set("w1", "w2"))
      nondet a = oneOf(AGENTS)
      all {
        st.companyStatus == "active", st.workStatus.get(w) == WNone, pathTaken(st.workStatus, st.workPath, w, "f1"),
        st' = { ...st, workStatus: st.workStatus.set(w, WQueued), owner: st.owner.set(w, a), workPath: st.workPath.set(w, "f1") },
      }
    },
  }

  action mutantDuplicateSignalCreatesDuplicateWorkStep = any {
    enqueueAssignedWork("w1", "a1", "f1"),
    dispatchWork("w1"),
    w1SendOutboundAction,
    arriveExternalSignal,
    all {
      st.seenExternalEventIds.contains("ev1"),
      st' = { ...st, signalCount: st.signalCount + 1, tripped: st.tripped.union(Set("dup_signal")) },
    },
  }

  action mutantAcceptForgedWebhookSignalStep = any {
    enqueueAssignedWork("w1", "a1", "f1"),
    dispatchWork("w1"),
    w1SendOutboundAction,
    all {
      st.w1ActionSent,
      not(st.seenExternalEventIds.contains("ev_forged")),
      st' = {
        ...st,
        signalCount: st.signalCount + 1,
        seenExternalEventIds: st.seenExternalEventIds.union(Set("ev_forged")),
      },
    },
  }

  // ---- Non-Negotiable Safety Invariants ----
  val allInvariants: bool = all {
    st.signalCount == st.seenExternalEventIds.size(),
    st.seenExternalEventIds.subseteq(AUTHENTIC_EVENTS),
    st.treeSpend <= 2,
    st.triggerFailures <= 2,
    WORKS.forall(w => st.workStatus.get(w) == WOpen implies st.owner.get(w) == "none"),
    WORKS.forall(w => (isActive(st.workStatus.get(w)) and st.workStatus.get(w) != WOpen) implies st.owner.get(w) != "none"),
    WORKS.forall(w1 => WORKS.forall(w2 =>
      (w1 != w2 and st.workStatus.get(w1) == WRunning and st.workStatus.get(w2) == WRunning)
        implies partitionOf(w1) != partitionOf(w2)
    )),
    runningCount(st.workStatus) <= MAX_CONCURRENT,
    AGENTS.forall(a => runningByAgent(st.workStatus, st.owner, a) <= MAX_PER_AGENT),
    WORKS.forall(w1 => WORKS.forall(w2 =>
      (w1 != w2 and isActive(st.workStatus.get(w1)) and isActive(st.workStatus.get(w2)))
        implies st.workPath.get(w1) != st.workPath.get(w2)
    )),
    st.tripped.size() == 0,
    st.companyStatus == "paused" implies runningCount(st.workStatus) == 0,
    WORKS.forall(w => (st.workStatus.get(w) == WRunning) == st.activeRuns.contains(w)),
  }

  // ---- Milestone Reachability Observations ----
  val reachedOpenBoardClaimed: bool = st.obs.contains("open_claimed")
  val reachedSameAgentMultiPartitionParallel: bool = st.obs.contains("same_agent_parallel")
  val reachedP1ReservedSlotBlockedLowPriority: bool = st.obs.contains("p1_blocked_low")
  val reachedP1UsedReservedSlot: bool = st.obs.contains("p1_used_reserve")
  val reachedSignalBeforeWaitImmediateReturn: bool = st.obs.contains("signal_before_wait")
  val reachedAsyncSignalWokeWaitingWork: bool = st.obs.contains("async_signal_wake")
  val reachedWaitDeadlineExpiredWake: bool = st.obs.contains("wait_deadline_wake")
  val reachedDependencyFailureImmediateWake: bool = st.obs.contains("dep_failure_wake")
  val reachedCascadingCancel: bool = st.obs.contains("cascading_cancel")
  val reachedCrashLeaseRecovery: bool = st.obs.contains("lease_recovered")
  val reachedSilentNoOpTerminal: bool = WORKS.exists(w => st.workStatus.get(w) == WNoOp)
  val reachedSignalDuplicateDropped: bool = st.obs.contains("signal_dedup_dropped")
  val reachedForgedSignalRejected: bool = st.obs.contains("forged_signal_rejected")
  val reachedTriggerCircuitBreaker: bool = st.obs.contains("trigger_circuit_tripped")
  val reachedTreeBudgetCapBlocked: bool = st.obs.contains("tree_budget_capped")
}
