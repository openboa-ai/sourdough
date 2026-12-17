// Single-source Quint formal protocol model for Sourdough's Upgraded External Gateway:
// Read vs ExternalWrite/Financial separation (read timeouts retry cleanly without founder deadlock),
// Query-First deterministic reconciliation before founder Proposal, cross-month budget conservation,
// MCP tool-definition hash pinning (rug-pull fail-closed + critical Finding + re-pin recovery),
// circuit breaker on UNKNOWN writes, 0ms Company Pause, and crash recovery.
module external_gateway {
  type ActionStatus =
    | SNone | SHeld | SExecuting | SSucceeded | SFailed | SUnknown | SReconciled | SCancelled

  type ProbeState = PNone | PPending | PMatchedCommitted | PMatchedFailed | PInconclusive
  type UpstreamTruth = UNone | UCommitted | URejected

  type State = {
    companyStatus: str,
    currentMonth: str,
    budget: str -> int,
    readStatus: ActionStatus,
    readAttempts: int,
    writeStatus: str -> ActionStatus,
    budgetReserved: str -> bool,
    writeWindow: str -> str,
    approvalPending: str -> bool,
    probeState: str -> ProbeState,
    reconcileProposal: str -> bool,
    inflightRead: bool,
    inflightWrites: Set[str],
    upstreamDone: str -> UpstreamTruth,
    pinnedToolsHash: str,
    upstreamToolsHash: str,
    approvedHashes: Set[str],
    dispatchedToolsHash: str -> str,
    rugPullFindingOpen: bool,
    tripped: Set[str],
    obs: Set[str],
    lastOp: { kind: str, target: str, outcome: str },
  }

  val READ_ID: str = "r1"
  val WRITES: Set[str] = Set("w1", "w2")
  val MONTHS: Set[str] = Set("m1", "m2")
  val AUTO_APPROVE_CAP: int = 2
  val MONTHLY_CAP: int = 3

  pure def costOf(w: str): int = if (w == "w1") 2 else 3
  pure def hasUnknownWrite(ws: str -> ActionStatus): bool = WRITES.exists(w => ws.get(w) == SUnknown)
  pure def sumReservedIn(m: str, res: str -> bool, win: str -> str): int =
    WRITES.fold(0, (acc, w) => if (res.get(w) and win.get(w) == m) acc + costOf(w) else acc)

  var st: State

  action init = all {
    st' = {
      companyStatus: "active",
      currentMonth: "m1",
      budget: Map("m1" -> 0, "m2" -> 0),
      readStatus: SNone,
      readAttempts: 0,
      writeStatus: Map("w1" -> SNone, "w2" -> SNone),
      budgetReserved: Map("w1" -> false, "w2" -> false),
      writeWindow: Map("w1" -> "none", "w2" -> "none"),
      approvalPending: Map("w1" -> false, "w2" -> false),
      probeState: Map("w1" -> PNone, "w2" -> PNone),
      reconcileProposal: Map("w1" -> false, "w2" -> false),
      inflightRead: false,
      inflightWrites: Set(),
      upstreamDone: Map("w1" -> UNone, "w2" -> UNone),
      pinnedToolsHash: "h1",
      upstreamToolsHash: "h1",
      approvedHashes: Set("h1"),
      dispatchedToolsHash: Map("w1" -> "none", "w2" -> "none"),
      rugPullFindingOpen: false,
      tripped: Set(),
      obs: Set(),
      lastOp: { kind: "init", target: "", outcome: "" },
    }
  }

  action startRead: bool = all {
    st.companyStatus == "active",
    st.upstreamToolsHash == st.pinnedToolsHash,
    st.readStatus == SNone or st.readStatus == SFailed,
    st.readAttempts < 2,
    not(st.inflightRead),
    st' = { ...st, readStatus: SExecuting, readAttempts: st.readAttempts + 1, inflightRead: true,
            lastOp: { kind: "start_read", target: READ_ID, outcome: "" } },
  }

  action readTimeoutToRetryableFailed: bool = all {
    st.inflightRead,
    st.readStatus == SExecuting,
    st' = { ...st, readStatus: SFailed, inflightRead: false,
            lastOp: { kind: "read_timeout_failed", target: READ_ID, outcome: "retryable_failed" } },
  }

  action readCompleteSuccess: bool = all {
    st.inflightRead,
    st.readStatus == SExecuting,
    st' = {
      ...st,
      readStatus: SSucceeded,
      inflightRead: false,
      obs: if (st.readAttempts >= 2) st.obs.union(Set("read_retry_ok")) else st.obs,
      lastOp: { kind: "read_success", target: READ_ID, outcome: "succeeded" },
    },
  }

  action submitWriteAuto(w: str): bool = all {
    st.companyStatus == "active",
    st.upstreamToolsHash == st.pinnedToolsHash,
    st.writeStatus.get(w) == SNone,
    not(hasUnknownWrite(st.writeStatus)),
    costOf(w) <= AUTO_APPROVE_CAP,
    st.budget.get(st.currentMonth) + costOf(w) <= MONTHLY_CAP,
    st' = {
      ...st,
      writeStatus: st.writeStatus.set(w, SExecuting),
      budgetReserved: st.budgetReserved.set(w, true),
      writeWindow: st.writeWindow.set(w, st.currentMonth),
      budget: st.budget.set(st.currentMonth, st.budget.get(st.currentMonth) + costOf(w)),
      dispatchedToolsHash: st.dispatchedToolsHash.set(w, st.upstreamToolsHash),
      inflightWrites: st.inflightWrites.union(Set(w)),
      lastOp: { kind: "write_auto", target: w, outcome: "" },
    },
  }

  action submitWriteHeld(w: str): bool = all {
    st.companyStatus == "active",
    st.upstreamToolsHash == st.pinnedToolsHash,
    st.writeStatus.get(w) == SNone,
    not(hasUnknownWrite(st.writeStatus)),
    costOf(w) > AUTO_APPROVE_CAP or st.budget.get(st.currentMonth) + costOf(w) > MONTHLY_CAP,
    st' = {
      ...st,
      writeStatus: st.writeStatus.set(w, SHeld),
      approvalPending: st.approvalPending.set(w, true),
      lastOp: { kind: "write_held", target: w, outcome: "" },
    },
  }

  action approveHeldWrite(w: str): bool = all {
    st.companyStatus == "active",
    st.upstreamToolsHash == st.pinnedToolsHash,
    st.writeStatus.get(w) == SHeld,
    st.approvalPending.get(w),
    not(hasUnknownWrite(st.writeStatus)),
    st' = {
      ...st,
      writeStatus: st.writeStatus.set(w, SExecuting),
      approvalPending: st.approvalPending.set(w, false),
      budgetReserved: st.budgetReserved.set(w, true),
      writeWindow: st.writeWindow.set(w, st.currentMonth),
      budget: st.budget.set(st.currentMonth, st.budget.get(st.currentMonth) + costOf(w)),
      dispatchedToolsHash: st.dispatchedToolsHash.set(w, st.upstreamToolsHash),
      inflightWrites: st.inflightWrites.union(Set(w)),
      lastOp: { kind: "approve_write", target: w, outcome: "" },
    },
  }

  // Upstream MCP server silently mutates tool schemas/descriptions (rug pull)
  action upstreamRugPullTools: bool = all {
    st.upstreamToolsHash == "h1",
    st' = { ...st, upstreamToolsHash: "h2",
            lastOp: { kind: "mcp_upstream_drift", target: "h2", outcome: "unpinned" } },
  }

  // Gateway verifies pinned_tools_sha256 before dispatch: drift fails closed + critical Finding
  action blockRugPullMcpCall: bool = all {
    st.companyStatus == "active",
    st.upstreamToolsHash != st.pinnedToolsHash,
    not(st.rugPullFindingOpen),
    st' = {
      ...st,
      rugPullFindingOpen: true,
      obs: st.obs.union(Set("mcp_rug_pull_blocked")),
      lastOp: { kind: "mcp_rug_pull_block", target: st.upstreamToolsHash, outcome: "blocked" },
    },
  }

  // Founder inspects drift Finding and explicitly re-pins new MCP tool definition hash
  action founderRePinToolsHash: bool = all {
    st.rugPullFindingOpen,
    st.upstreamToolsHash != st.pinnedToolsHash,
    st' = {
      ...st,
      pinnedToolsHash: st.upstreamToolsHash,
      approvedHashes: st.approvedHashes.union(Set(st.upstreamToolsHash)),
      rugPullFindingOpen: false,
      obs: st.obs.union(Set("mcp_repin_recovered")),
      lastOp: { kind: "mcp_repin", target: st.upstreamToolsHash, outcome: "pinned" },
    },
  }

  action writeTimeoutUnknown(w: str): bool = {
    nondet truth = oneOf(Set(UCommitted, URejected))
    all {
      st.inflightWrites.contains(w),
      st.writeStatus.get(w) == SExecuting,
      st.upstreamDone.get(w) == UNone,
      st' = {
        ...st,
        upstreamDone: st.upstreamDone.set(w, truth),
        writeStatus: st.writeStatus.set(w, SUnknown),
        probeState: st.probeState.set(w, PPending),
        inflightWrites: st.inflightWrites.exclude(Set(w)),
        lastOp: { kind: "write_timeout_unknown", target: w, outcome: "" },
      },
    }
  }

  action queryFirstReconcileProbe(w: str): bool = {
    nondet inconclusive = oneOf(Set(true, false))
    val isRej = st.upstreamDone.get(w) == URejected
    val win = st.writeWindow.get(w)
    val addObs =
      (if (not(inconclusive) and not(isRej)) Set("qf_committed") else Set())
      .union(if (not(inconclusive) and isRej and st.currentMonth == "m2" and win == "m1") Set("qf_cross_month_refund") else Set())
    all {
      st.companyStatus == "active",
      st.writeStatus.get(w) == SUnknown,
      st.probeState.get(w) == PPending,
      st' = {
        ...st,
        probeState: st.probeState.set(w, if (inconclusive) PInconclusive else if (isRej) PMatchedFailed else PMatchedCommitted),
        writeStatus: if (inconclusive) st.writeStatus else st.writeStatus.set(w, SReconciled),
        reconcileProposal: if (inconclusive) st.reconcileProposal.set(w, true) else st.reconcileProposal,
        budgetReserved: if (not(inconclusive) and isRej) st.budgetReserved.set(w, false) else st.budgetReserved,
        budget: if (not(inconclusive) and isRej) st.budget.set(win, st.budget.get(win) - costOf(w)) else st.budget,
        obs: st.obs.union(addObs),
        lastOp: { kind: "query_first_probe", target: w, outcome: if (inconclusive) "inconclusive" else "resolved" },
      },
    }
  }

  action founderReconcileWrite(w: str): bool = {
    val isRej = st.upstreamDone.get(w) == URejected
    val win = st.writeWindow.get(w)
    all {
      st.writeStatus.get(w) == SUnknown,
      st.probeState.get(w) == PInconclusive,
      st.reconcileProposal.get(w),
      st' = {
        ...st,
        writeStatus: st.writeStatus.set(w, SReconciled),
        reconcileProposal: st.reconcileProposal.set(w, false),
        budgetReserved: if (isRej) st.budgetReserved.set(w, false) else st.budgetReserved,
        budget: if (isRej) st.budget.set(win, st.budget.get(win) - costOf(w)) else st.budget,
        obs: st.obs.union(Set("inconclusive_founder_reconcile")),
        lastOp: { kind: "founder_reconcile", target: w, outcome: if (isRej) "failed" else "succeeded" },
      },
    }
  }

  action monthRollover: bool = all {
    st.currentMonth == "m1",
    st' = { ...st, currentMonth: "m2", lastOp: { kind: "month_rollover", target: "", outcome: "" } },
  }

  action pauseCompany: bool = {
    nondet t1 = oneOf(Set(UCommitted, URejected))
    nondet t2 = oneOf(Set(UCommitted, URejected))
    val truthFor = Map("w1" -> t1, "w2" -> t2)
    val hadWrite = st.inflightWrites.size() > 0
    all {
      st.companyStatus == "active",
      st' = {
        ...st,
        companyStatus: "paused",
        readStatus: if (st.inflightRead) SFailed else st.readStatus,
        inflightRead: false,
        upstreamDone: WRITES.mapBy(w => if (st.inflightWrites.contains(w)) truthFor.get(w) else st.upstreamDone.get(w)),
        writeStatus: WRITES.mapBy(w => if (st.inflightWrites.contains(w)) SUnknown else st.writeStatus.get(w)),
        probeState: WRITES.mapBy(w => if (st.inflightWrites.contains(w)) PPending else st.probeState.get(w)),
        inflightWrites: Set(),
        obs: if (hadWrite) st.obs.union(Set("pause_write_unknown")) else st.obs,
        lastOp: { kind: "pause_company", target: "", outcome: "" },
      },
    }
  }

  action resumeCompany: bool = all {
    st.companyStatus == "paused",
    st' = { ...st, companyStatus: "active", lastOp: { kind: "resume_company", target: "", outcome: "" } },
  }

  action serverCrashAndRecover: bool = {
    nondet t1 = oneOf(Set(UCommitted, URejected))
    nondet t2 = oneOf(Set(UCommitted, URejected))
    val truthFor = Map("w1" -> t1, "w2" -> t2)
    val hadWrite = st.inflightWrites.size() > 0
    all {
      st.inflightRead or hadWrite,
      st' = {
        ...st,
        readStatus: if (st.inflightRead) SFailed else st.readStatus,
        inflightRead: false,
        upstreamDone: WRITES.mapBy(w => if (st.inflightWrites.contains(w)) truthFor.get(w) else st.upstreamDone.get(w)),
        writeStatus: WRITES.mapBy(w => if (st.writeStatus.get(w) == SExecuting) SUnknown else st.writeStatus.get(w)),
        probeState: WRITES.mapBy(w => if (st.writeStatus.get(w) == SExecuting) PPending else st.probeState.get(w)),
        inflightWrites: Set(),
        obs: if (hadWrite) st.obs.union(Set("crash_write_unknown")) else st.obs,
        lastOp: { kind: "crash_recover", target: "", outcome: "" },
      },
    }
  }

  action idempotentRetryWrite(w: str): bool = all {
    st.companyStatus == "active",
    st.writeStatus.get(w) != SNone,
    st' = { ...st, obs: st.obs.union(Set("idempotent_write_retry")), lastOp: { kind: "idempotent_retry", target: w, outcome: "dedup" } },
  }

  action step = any {
    startRead,
    readTimeoutToRetryableFailed,
    readCompleteSuccess,
    { nondet w = oneOf(WRITES); submitWriteAuto(w) },
    { nondet w = oneOf(WRITES); submitWriteHeld(w) },
    { nondet w = oneOf(WRITES); idempotentRetryWrite(w) },
    { nondet w = oneOf(WRITES); approveHeldWrite(w) },
    { nondet w = oneOf(WRITES); writeTimeoutUnknown(w) },
    { nondet w = oneOf(WRITES); queryFirstReconcileProbe(w) },
    { nondet w = oneOf(WRITES); founderReconcileWrite(w) },
    upstreamRugPullTools,
    blockRugPullMcpCall,
    founderRePinToolsHash,
    monthRollover,
    pauseCompany,
    resumeCompany,
    serverCrashAndRecover,
  }

  // ---- Deliberate Negative Mutant Steps (Anti-Gaming Gate) ----
  action mutantReadTimeoutCausesDeadlockStep = any {
    startRead,
    all {
      st.inflightRead, st.readStatus == SExecuting,
      st' = { ...st, readStatus: SUnknown, inflightRead: false, tripped: st.tripped.union(Set("read_deadlock")) },
    },
  }

  action mutantQueryFirstWrongMonthRefundStep = any {
    submitWriteAuto("w1"),
    writeTimeoutUnknown("w1"),
    monthRollover,
    all {
      st.companyStatus == "active", st.writeStatus.get("w1") == SUnknown, st.probeState.get("w1") == PPending,
      st.upstreamDone.get("w1") == URejected,
      st' = { ...st, probeState: st.probeState.set("w1", PMatchedFailed), writeStatus: st.writeStatus.set("w1", SReconciled),
              budgetReserved: st.budgetReserved.set("w1", false),
              budget: st.budget.set(st.currentMonth, st.budget.get(st.currentMonth) - costOf("w1")) },
    },
  }

  action mutantBlindRetryUnknownWriteStep = any {
    submitWriteAuto("w1"),
    submitWriteHeld("w2"),
    writeTimeoutUnknown("w1"),
    all {
      st.companyStatus == "active", hasUnknownWrite(st.writeStatus), st.writeStatus.get("w2") == SHeld, st.approvalPending.get("w2"),
      st' = { ...st, writeStatus: st.writeStatus.set("w2", SExecuting), approvalPending: st.approvalPending.set("w2", false),
              budgetReserved: st.budgetReserved.set("w2", true), writeWindow: st.writeWindow.set("w2", st.currentMonth),
              budget: st.budget.set(st.currentMonth, st.budget.get(st.currentMonth) + costOf("w2")),
              inflightWrites: st.inflightWrites.union(Set("w2")), tripped: st.tripped.union(Set("circuit_broken")) },
    },
  }

  action mutantAcceptUnpinnedRugPullToolStep = any {
    upstreamRugPullTools,
    all {
      st.companyStatus == "active",
      st.upstreamToolsHash != st.pinnedToolsHash,
      st.writeStatus.get("w1") == SNone,
      st' = {
        ...st,
        writeStatus: st.writeStatus.set("w1", SExecuting),
        budgetReserved: st.budgetReserved.set("w1", true),
        writeWindow: st.writeWindow.set("w1", st.currentMonth),
        budget: st.budget.set(st.currentMonth, st.budget.get(st.currentMonth) + costOf("w1")),
        dispatchedToolsHash: st.dispatchedToolsHash.set("w1", st.upstreamToolsHash),
        inflightWrites: st.inflightWrites.union(Set("w1")),
      },
    },
  }

  // ---- Non-Negotiable Safety Invariants ----
  val allInvariants: bool = all {
    st.readStatus != SUnknown,
    st.tripped.size() == 0,
    MONTHS.forall(m => st.budget.get(m) >= 0),
    MONTHS.forall(m => st.budget.get(m) == sumReservedIn(m, st.budgetReserved, st.writeWindow)),
    WRITES.forall(w => st.upstreamDone.get(w) == UCommitted implies st.budgetReserved.get(w)),
    WRITES.forall(w => st.upstreamDone.get(w) != UNone implies st.writeStatus.get(w) != SExecuting),
    WRITES.forall(w => st.reconcileProposal.get(w) implies (st.writeStatus.get(w) == SUnknown and st.probeState.get(w) == PInconclusive)),
    WRITES.forall(w => st.dispatchedToolsHash.get(w) == "none" or st.approvedHashes.contains(st.dispatchedToolsHash.get(w))),
    st.rugPullFindingOpen implies (st.upstreamToolsHash != st.pinnedToolsHash),
    st.companyStatus == "paused" implies (not(st.inflightRead) and st.inflightWrites.size() == 0),
    WRITES.forall(w => (st.writeStatus.get(w) == SExecuting) == st.inflightWrites.contains(w)),
    (st.readStatus == SExecuting) == st.inflightRead,
  }

  // ---- Milestone Reachability Observations ----
  val reachedReadTimeoutRetrySucceeded: bool = st.obs.contains("read_retry_ok")
  val reachedQueryFirstAutoReconcileCommitted: bool = st.obs.contains("qf_committed")
  val reachedQueryFirstCrossMonthRefund: bool = st.obs.contains("qf_cross_month_refund")
  val reachedProbeInconclusiveFounderReconcile: bool = st.obs.contains("inconclusive_founder_reconcile")
  val reachedPauseInterruptedWriteToUnknown: bool = st.obs.contains("pause_write_unknown")
  val reachedCrashRecoveredWriteToUnknown: bool = st.obs.contains("crash_write_unknown")
  val reachedIdempotentWriteRetry: bool = st.obs.contains("idempotent_write_retry")
  val reachedMcpRugPullBlocked: bool = st.obs.contains("mcp_rug_pull_blocked")
  val reachedMcpRePinRecovered: bool = st.obs.contains("mcp_repin_recovered")
}
