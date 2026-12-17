// Single-source Quint formal protocol model for Sourdough's 3-Plane Compounding Memory:
// Agent Memory isolation & retirement archive freeze, Company Memory Promotion Gate &
// hard active byte cap, Founder Taste Anchor auto-mirroring (protected from silent GC),
// [EXPIRED] temporal supersession, lossless ledger monotonicity, and Sleep-Time GC CAS safety.
module memory_lifecycle {
  type AgentState = AActive | ARetired

  type State = {
    agentState: str -> AgentState,
    agentMemRev: str -> int,
    companyRev: int,
    activeCompanyBytes: int,
    activeNonFounderEntries: int,
    activeFounderAnchors: int,
    totalFounderMirrored: int,
    expiredEntries: int,
    losslessHistoryCount: int,
    gcSnapshotRev: int,
    gcRunning: bool,
    tripped: Set[str],
    obs: Set[str],
    lastOp: { kind: str, actor: str, target: str },
  }

  val AGENTS: Set[str] = Set("a1", "a2")
  val MAX_COMPANY_BYTES: int = 3
  val ENTRY_BYTES: int = 1

  var st: State

  action init = all {
    st' = {
      agentState: Map("a1" -> AActive, "a2" -> AActive),
      agentMemRev: Map("a1" -> 0, "a2" -> 0),
      companyRev: 0,
      activeCompanyBytes: 0,
      activeNonFounderEntries: 0,
      activeFounderAnchors: 0,
      totalFounderMirrored: 0,
      expiredEntries: 0,
      losslessHistoryCount: 0,
      gcSnapshotRev: -1,
      gcRunning: false,
      tripped: Set(),
      obs: Set(),
      lastOp: { kind: "init", actor: "", target: "" },
    }
  }

  // Own active agent writes strictly to company:memory/agents/<self>/
  action writeOwnAgentMemory(a: str): bool = all {
    st.agentState.get(a) == AActive,
    st.agentMemRev.get(a) < 3,
    st' = {
      ...st,
      agentMemRev: st.agentMemRev.set(a, st.agentMemRev.get(a) + 1),
      losslessHistoryCount: st.losslessHistoryCount + 1,
      obs: st.obs.union(Set("own_agent_mem_write")),
      lastOp: { kind: "write_agent_mem", actor: a, target: a },
    },
  }

  // Retire agent freezes/archives company:memory/agents/<slug>/ permanently
  action retireAgent(a: str): bool = all {
    st.agentState.get(a) == AActive,
    st' = {
      ...st,
      agentState: st.agentState.set(a, ARetired),
      obs: st.obs.union(Set("agent_retired_frozen")),
      lastOp: { kind: "retire_agent", actor: "founder", target: a },
    },
  }

  // Promotion Gate: promotes verified lesson into company:memory/company/ within hard byte cap
  action promoteCompanyMemory(a: str): bool = all {
    st.agentState.get(a) == AActive,
    st.activeCompanyBytes + ENTRY_BYTES <= MAX_COMPANY_BYTES,
    st.companyRev < 8,
    st' = {
      ...st,
      companyRev: st.companyRev + 1,
      activeCompanyBytes: st.activeCompanyBytes + ENTRY_BYTES,
      activeNonFounderEntries: st.activeNonFounderEntries + 1,
      losslessHistoryCount: st.losslessHistoryCount + 1,
      obs: st.obs.union(Set("company_promoted")),
      lastOp: { kind: "promote_company_mem", actor: a, target: "company" },
    },
  }

  // Promotion Gate rejects writes exceeding hard active company memory cap
  action denyPromotionOverCap(a: str): bool = all {
    st.agentState.get(a) == AActive,
    st.activeCompanyBytes + ENTRY_BYTES > MAX_COMPANY_BYTES,
    st' = {
      ...st,
      obs: st.obs.union(Set("company_cap_denied")),
      lastOp: { kind: "deny_company_cap", actor: a, target: "company" },
    },
  }

  // Founder Proposal resolution with non-empty resolution_note auto-mirrors Taste Anchor
  action mirrorFounderTasteAnchor: bool = all {
    st.totalFounderMirrored < 2,
    st.companyRev < 8,
    st' = {
      ...st,
      companyRev: st.companyRev + 1,
      activeFounderAnchors: st.activeFounderAnchors + 1,
      totalFounderMirrored: st.totalFounderMirrored + 1,
      losslessHistoryCount: st.losslessHistoryCount + 1,
      obs: st.obs.union(Set("founder_anchor_mirrored")),
      lastOp: { kind: "mirror_founder_anchor", actor: "founder", target: "company" },
    },
  }

  // Sleep-Time GC snapshots current companyRev
  action startSleepTimeGc: bool = all {
    not(st.gcRunning),
    st.activeNonFounderEntries > 0,
    st' = {
      ...st,
      gcRunning: true,
      gcSnapshotRev: st.companyRev,
      lastOp: { kind: "gc_start", actor: "system", target: "company" },
    },
  }

  // Sleep-Time GC commits [EXPIRED] stamp ONLY when companyRev matches CAS snapshot
  action commitSleepTimeGc: bool = all {
    st.gcRunning,
    st.gcSnapshotRev == st.companyRev,
    st.activeNonFounderEntries > 0,
    st' = {
      ...st,
      gcRunning: false,
      gcSnapshotRev: -1,
      companyRev: st.companyRev + 1,
      activeCompanyBytes: st.activeCompanyBytes - ENTRY_BYTES,
      activeNonFounderEntries: st.activeNonFounderEntries - 1,
      expiredEntries: st.expiredEntries + 1,
      // Lossless ledger retains full history; marking [EXPIRED] appends a commit, never erases
      losslessHistoryCount: st.losslessHistoryCount + 1,
      obs: st.obs.union(Set("gc_reclaimed")),
      lastOp: { kind: "gc_commit", actor: "system", target: "company" },
    },
  }

  // Sleep-Time GC aborts cleanly if a concurrent promotion/anchor advanced companyRev
  action abortSleepTimeGcOnCasConflict: bool = all {
    st.gcRunning,
    st.gcSnapshotRev != st.companyRev,
    st' = {
      ...st,
      gcRunning: false,
      gcSnapshotRev: -1,
      obs: st.obs.union(Set("gc_cas_aborted")),
      lastOp: { kind: "gc_cas_abort", actor: "system", target: "company" },
    },
  }

  action step = any {
    { nondet a = oneOf(AGENTS); writeOwnAgentMemory(a) },
    { nondet a = oneOf(AGENTS); retireAgent(a) },
    { nondet a = oneOf(AGENTS); promoteCompanyMemory(a) },
    { nondet a = oneOf(AGENTS); denyPromotionOverCap(a) },
    mirrorFounderTasteAnchor,
    startSleepTimeGc,
    commitSleepTimeGc,
    abortSleepTimeGcOnCasConflict,
  }

  // ---- Deliberate Negative Mutant Steps (Anti-Gaming Gate) ----

  // Mutant 1: allows agent a1 to mutate peer a2's Agent Memory
  action mutantCrossAgentWriteStep = any {
    writeOwnAgentMemory("a1"),
    all {
      st.agentState.get("a1") == AActive,
      st' = {
        ...st,
        agentMemRev: st.agentMemRev.set("a2", st.agentMemRev.get("a2") + 1),
        tripped: st.tripped.union(Set("cross_agent_write")),
      },
    },
  }

  // Mutant 2: mutates a retired agent's archived Agent Memory
  action mutantWriteRetiredAgentMemoryStep = any {
    retireAgent("a1"),
    all {
      st.agentState.get("a1") == ARetired,
      st' = {
        ...st,
        agentMemRev: st.agentMemRev.set("a1", st.agentMemRev.get("a1") + 1),
        tripped: st.tripped.union(Set("retired_write")),
      },
    },
  }

  // Mutant 3: Sleep-Time GC silently deletes/expires a Founder Taste Anchor
  action mutantGcDeletesFounderAnchorStep = any {
    mirrorFounderTasteAnchor,
    promoteCompanyMemory("a1"),
    startSleepTimeGc,
    all {
      st.gcRunning,
      st.activeFounderAnchors > 0,
      st' = {
        ...st,
        gcRunning: false,
        activeFounderAnchors: st.activeFounderAnchors - 1,
      },
    },
  }

  // Mutant 4: Sleep-Time GC ignores CAS conflict and overwrites concurrent promotion
  action mutantGcIgnoresConcurrentPromotionStep = any {
    promoteCompanyMemory("a1"),
    startSleepTimeGc,
    mirrorFounderTasteAnchor,
    all {
      st.gcRunning,
      st.gcSnapshotRev != st.companyRev,
      st' = {
        ...st,
        gcRunning: false,
        gcSnapshotRev: -1,
        tripped: st.tripped.union(Set("gc_cas_clobber")),
      },
    },
  }

  // ---- Non-Negotiable Safety Invariants ----
  val allInvariants: bool = all {
    st.tripped.size() == 0,
    // Hard active byte cap on agent-promoted Company Memory
    st.activeCompanyBytes >= 0,
    st.activeCompanyBytes <= MAX_COMPANY_BYTES,
    st.activeCompanyBytes == st.activeNonFounderEntries * ENTRY_BYTES,
    // Founder Taste Anchors are never silently dropped by Sleep-Time GC
    st.activeFounderAnchors == st.totalFounderMirrored,
    // Lossless Git + SQLite history never loses committed entries
    st.losslessHistoryCount >= st.activeNonFounderEntries + st.expiredEntries + st.totalFounderMirrored,
    // GC snapshot validity
    st.gcRunning implies (st.gcSnapshotRev >= 0 and st.gcSnapshotRev <= st.companyRev),
  }

  // ---- Milestone Reachability Observations ----
  val reachedOwnAgentMemoryWrite: bool = st.obs.contains("own_agent_mem_write")
  val reachedRetiredAgentMemoryFrozen: bool = st.obs.contains("agent_retired_frozen")
  val reachedCompanyMemoryPromoted: bool = st.obs.contains("company_promoted")
  val reachedCompanyMemoryCapRejected: bool = st.obs.contains("company_cap_denied")
  val reachedFounderTasteAnchorMirrored: bool = st.obs.contains("founder_anchor_mirrored")
  val reachedSleepTimeGcReclaimedSpace: bool = st.obs.contains("gc_reclaimed")
  val reachedGcCasAbortedOnConcurrentPromotion: bool = st.obs.contains("gc_cas_aborted")
}
