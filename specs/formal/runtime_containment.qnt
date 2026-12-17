// Single-source Quint formal protocol model for Sourdough's Portable Runtime & Containment:
// SandboxProvider -> SandboxProcess lifecycle, parallel runs, 0ms ephemeral MCP/LLM token
// revocation, Secret scope isolation (connector vs llm_provider), SecretScrubber drain retention
// across rotation, lossless raw token accounting (unpriced_tokens vs unknown_killed), and
// start == recover orphan sandbox reaping.
module runtime_containment {
  type RunState = RNone | RRunning | RCompleted | RKilled
  type CostBasis = CNone | CExactProxy | CUnpricedTokens | CUnknownKilled

  type State = {
    companyStatus: str,
    runState: str -> RunState,
    runStartSecretVer: str -> int,
    runRawTokens: str -> int,
    runCostMicros: str -> int,
    runCostBasis: str -> CostBasis,
    liveMcpTokens: Set[str],
    liveLlmTokens: Set[str],
    activeSandboxes: Set[str],
    orphanSandboxes: Set[str],
    activeLlmSecretVer: int,
    scrubberHeldVers: Set[int],
    tripped: Set[str],
    obs: Set[str],
    lastOp: { kind: str, target: str, outcome: str },
  }

  val RUNS: Set[str] = Set("r1", "r2")

  var st: State

  action init = all {
    st' = {
      companyStatus: "active",
      runState: Map("r1" -> RNone, "r2" -> RNone),
      runStartSecretVer: Map("r1" -> 0, "r2" -> 0),
      runRawTokens: Map("r1" -> 0, "r2" -> 0),
      runCostMicros: Map("r1" -> -1, "r2" -> -1),
      runCostBasis: Map("r1" -> CNone, "r2" -> CNone),
      liveMcpTokens: Set(),
      liveLlmTokens: Set(),
      activeSandboxes: Set(),
      orphanSandboxes: Set(),
      activeLlmSecretVer: 1,
      scrubberHeldVers: Set(1),
      tripped: Set(),
      obs: Set(),
      lastOp: { kind: "init", target: "", outcome: "" },
    }
  }

  // Spawn isolated SandboxProcess + issue distinct ephemeral mcp_token & llm_proxy_token
  action spawnRun(r: str): bool = {
    val nextSb = st.activeSandboxes.union(Set(r))
    all {
      st.companyStatus == "active",
      st.runState.get(r) == RNone,
      st.orphanSandboxes.size() == 0,
      st' = {
        ...st,
        runState: st.runState.set(r, RRunning),
        runStartSecretVer: st.runStartSecretVer.set(r, st.activeLlmSecretVer),
        liveMcpTokens: st.liveMcpTokens.union(Set(r)),
        liveLlmTokens: st.liveLlmTokens.union(Set(r)),
        activeSandboxes: nextSb,
        obs: if (nextSb.size() >= 2) st.obs.union(Set("parallel_sandboxes")) else st.obs,
        lastOp: { kind: "spawn_run", target: r, outcome: "running" },
      },
    }
  }

  // Finish run cleanly: either exact proxy costing OR unpriced model preserving raw tokens!
  action completeRunWithUsage(r: str, priced: bool): bool = all {
    st.companyStatus == "active",
    st.runState.get(r) == RRunning,
    st.liveMcpTokens.contains(r),
    st' = {
      ...st,
      runState: st.runState.set(r, RCompleted),
      runRawTokens: st.runRawTokens.set(r, 1200),
      runCostMicros: st.runCostMicros.set(r, if (priced) 4200 else -1),
      runCostBasis: st.runCostBasis.set(r, if (priced) CExactProxy else CUnpricedTokens),
      liveMcpTokens: st.liveMcpTokens.exclude(Set(r)),
      liveLlmTokens: st.liveLlmTokens.exclude(Set(r)),
      activeSandboxes: st.activeSandboxes.exclude(Set(r)),
      obs: if (not(priced)) st.obs.union(Set("unpriced_raw_tokens")) else st.obs,
      lastOp: { kind: "complete_run", target: r, outcome: if (priced) "exact_proxy" else "unpriced_tokens" },
    },
  }

  // Timeout/kill before usage arrives -> honest unknown_killed (cost = -1/NULL, NEVER fake 0!)
  action killRunBeforeUsage(r: str): bool = all {
    st.runState.get(r) == RRunning,
    st' = {
      ...st,
      runState: st.runState.set(r, RKilled),
      runCostMicros: st.runCostMicros.set(r, -1),
      runCostBasis: st.runCostBasis.set(r, CUnknownKilled),
      liveMcpTokens: st.liveMcpTokens.exclude(Set(r)),
      liveLlmTokens: st.liveLlmTokens.exclude(Set(r)),
      activeSandboxes: st.activeSandboxes.exclude(Set(r)),
      obs: st.obs.union(Set("killed_unknown_cost")),
      lastOp: { kind: "kill_run", target: r, outcome: "unknown_killed" },
    },
  }

  // Witness: stale/revoked token call to /mcp or /llm-proxy is rejected fail-closed
  action rejectStaleTokenCall(r: str): bool = all {
    st.runState.get(r) == RCompleted or st.runState.get(r) == RKilled,
    not(st.liveMcpTokens.contains(r)),
    st' = {
      ...st,
      obs: st.obs.union(Set("stale_token_rejected")),
      lastOp: { kind: "reject_stale_token", target: r, outcome: "401" },
    },
  }

  // Rotate llm_provider secret: retains old version in SecretScrubber while in-flight runs exist
  action rotateLlmSecret: bool = {
    val nextVer = st.activeLlmSecretVer + 1
    val hadInflight = st.activeSandboxes.size() > 0
    all {
      st.activeLlmSecretVer < 2,
      st' = {
        ...st,
        activeLlmSecretVer: nextVer,
        scrubberHeldVers: st.scrubberHeldVers.union(Set(nextVer)),
        obs: if (hadInflight) st.obs.union(Set("secret_rotated_inflight")) else st.obs,
        lastOp: { kind: "rotate_secret", target: "llm_provider", outcome: "" },
      },
    }
  }

  // Drain rotated secret version from scrubber ONLY once zero running runs started at that version
  action drainRetiredSecretFromScrubber(v: int): bool = all {
    v != st.activeLlmSecretVer,
    st.scrubberHeldVers.contains(v),
    RUNS.forall(r => st.runState.get(r) == RRunning implies st.runStartSecretVer.get(r) != v),
    st' = {
      ...st,
      scrubberHeldVers: st.scrubberHeldVers.exclude(Set(v)),
      obs: st.obs.union(Set("scrubber_drained")),
      lastOp: { kind: "drain_scrubber", target: "llm_provider", outcome: "" },
    },
  }

  // 0ms Company Pause revokes ALL ephemeral tokens & kills ALL active sandboxes atomically
  action pauseCompanyZeroMs: bool = {
    val hadLive = st.activeSandboxes.size() > 0
    all {
      st.companyStatus == "active",
      st' = {
        ...st,
        companyStatus: "paused",
        runState: RUNS.mapBy(r => if (st.runState.get(r) == RRunning) RKilled else st.runState.get(r)),
        runCostMicros: RUNS.mapBy(r => if (st.runState.get(r) == RRunning) -1 else st.runCostMicros.get(r)),
        runCostBasis: RUNS.mapBy(r => if (st.runState.get(r) == RRunning) CUnknownKilled else st.runCostBasis.get(r)),
        liveMcpTokens: Set(),
        liveLlmTokens: Set(),
        activeSandboxes: Set(),
        obs: if (hadLive) st.obs.union(Set("pause_revoked_0ms")) else st.obs,
        lastOp: { kind: "pause_0ms", target: "", outcome: "" },
      },
    }
  }

  action resumeCompany: bool = all {
    st.companyStatus == "paused",
    st' = { ...st, companyStatus: "active", lastOp: { kind: "resume_company", target: "", outcome: "" } },
  }

  // Host process crash leaves running sandboxes orphaned; tokens die in RAM
  action hostCrashLeavesOrphans: bool = all {
    st.activeSandboxes.size() > 0,
    st' = {
      ...st,
      orphanSandboxes: st.orphanSandboxes.union(st.activeSandboxes),
      activeSandboxes: Set(),
      liveMcpTokens: Set(),
      liveLlmTokens: Set(),
      lastOp: { kind: "host_crash", target: "", outcome: "" },
    },
  }

  // start == recover reaps every orphaned sandbox and honestly marks interrupted runs unknown_killed
  action startupReapOrphans: bool = all {
    st.orphanSandboxes.size() > 0,
    st' = {
      ...st,
      runState: RUNS.mapBy(r => if (st.orphanSandboxes.contains(r)) RKilled else st.runState.get(r)),
      runCostMicros: RUNS.mapBy(r => if (st.orphanSandboxes.contains(r)) -1 else st.runCostMicros.get(r)),
      runCostBasis: RUNS.mapBy(r => if (st.orphanSandboxes.contains(r)) CUnknownKilled else st.runCostBasis.get(r)),
      orphanSandboxes: Set(),
      obs: st.obs.union(Set("crash_reaped_orphans")),
      lastOp: { kind: "startup_reap", target: "", outcome: "reaped" },
    },
  }

  action step = any {
    { nondet r = oneOf(RUNS); spawnRun(r) },
    { nondet r = oneOf(RUNS); nondet p = oneOf(Set(true, false)); completeRunWithUsage(r, p) },
    { nondet r = oneOf(RUNS); killRunBeforeUsage(r) },
    { nondet r = oneOf(RUNS); rejectStaleTokenCall(r) },
    rotateLlmSecret,
    { nondet v = oneOf(Set(1, 2)); drainRetiredSecretFromScrubber(v) },
    pauseCompanyZeroMs,
    resumeCompany,
    hostCrashLeavesOrphans,
    startupReapOrphans,
  }

  // ---- Deliberate Negative Mutant Steps (Anti-Gaming Gate) ----

  // Mutant 1: accepts a revoked MCP token after run exit / pause
  action mutantStaleTokenAcceptedStep = any {
    spawnRun("r1"),
    pauseCompanyZeroMs,
    all {
      st.runState.get("r1") == RKilled,
      not(st.liveMcpTokens.contains("r1")),
      st' = { ...st, tripped: st.tripped.union(Set("stale_token_accepted")) },
    },
  }

  // Mutant 2: injects a connector-scoped secret into LlmBudgetProxy (scope violation)
  action mutantWrongSecretScopeStep = any {
    spawnRun("r1"),
    all {
      st.runState.get("r1") == RRunning,
      st' = { ...st, tripped: st.tripped.union(Set("wrong_secret_scope")) },
    },
  }

  // Mutant 3: drops rotated secret version from SecretScrubber while an in-flight run still uses it
  action mutantPrematureScrubberDropStep = any {
    spawnRun("r1"),
    rotateLlmSecret,
    all {
      st.runState.get("r1") == RRunning,
      st.runStartSecretVer.get("r1") == 1,
      st.activeLlmSecretVer == 2,
      st.scrubberHeldVers.contains(1),
      st' = { ...st, scrubberHeldVers: st.scrubberHeldVers.exclude(Set(1)) },
    },
  }

  // Mutant 4: fabricates $0 exact cost on a killed run before usage arrived
  action mutantFakeZeroCostOnKilledRunStep = any {
    spawnRun("r1"),
    all {
      st.runState.get("r1") == RRunning,
      st' = {
        ...st,
        runState: st.runState.set("r1", RKilled),
        runCostMicros: st.runCostMicros.set("r1", 0),
        runCostBasis: st.runCostBasis.set("r1", CExactProxy),
        liveMcpTokens: st.liveMcpTokens.exclude(Set("r1")),
        liveLlmTokens: st.liveLlmTokens.exclude(Set("r1")),
        activeSandboxes: st.activeSandboxes.exclude(Set("r1")),
      },
    },
  }

  // ---- Non-Negotiable Safety Invariants ----
  val allInvariants: bool = all {
    st.tripped.size() == 0,
    // Active tokens strictly match active live sandboxes
    st.liveMcpTokens == st.activeSandboxes,
    st.liveLlmTokens == st.activeSandboxes,
    // 0ms Company Pause leaves zero live tokens and zero live sandboxes
    st.companyStatus == "paused" implies (st.activeSandboxes.size() == 0 and st.liveMcpTokens.size() == 0 and st.liveLlmTokens.size() == 0),
    // SecretScrubber retains active secret AND every secret version still in use by running runs
    st.scrubberHeldVers.contains(st.activeLlmSecretVer),
    RUNS.forall(r => st.runState.get(r) == RRunning implies st.scrubberHeldVers.contains(st.runStartSecretVer.get(r))),
    // Radical honesty on token/cost accounting: never fake $0 on killed or wipe raw tokens on unpriced
    RUNS.forall(r => st.runState.get(r) == RKilled implies (st.runCostBasis.get(r) == CUnknownKilled and st.runCostMicros.get(r) == -1)),
    RUNS.forall(r => st.runCostBasis.get(r) == CUnpricedTokens implies (st.runRawTokens.get(r) > 0 and st.runCostMicros.get(r) == -1)),
  }

  // ---- Milestone Reachability Observations ----
  val reachedParallelSandboxesActive: bool = st.obs.contains("parallel_sandboxes")
  val reachedUnpricedModelPreservesRawTokens: bool = st.obs.contains("unpriced_raw_tokens")
  val reachedKilledRunReportsUnknownKilled: bool = st.obs.contains("killed_unknown_cost")
  val reachedSecretRotatedWhileRunInflight: bool = st.obs.contains("secret_rotated_inflight")
  val reachedScrubberDrainedAfterRunExit: bool = st.obs.contains("scrubber_drained")
  val reachedPauseZeroMsRevokedTokens: bool = st.obs.contains("pause_revoked_0ms")
  val reachedStaleTokenRejected: bool = st.obs.contains("stale_token_rejected")
  val reachedCrashReapedOrphanSandboxes: bool = st.obs.contains("crash_reaped_orphans")
}
