// Single-source Quint formal model for Sourdough's 3-Phase MergeGate (SQLite WAL + bare workspace.git).
// Verified by scripts/verify_formal.py (50,000-sample Rust simulation, 14 milestone observations,
// 3 negative mutants) and replayed live via ephemeral ITF traces in test_merge_gate_formal_mbt.py.
//
// Scope / abstraction notes:
//   - latestUpdateSeq models the founder-steer freshness sequence. System-appended updates
//     (pause_company on running tasks, stale-approval requeue, startup orphan recovery) only fire
//     when no proposal is pending, preserving exact freshness bisimulation with SQLite.
//   - Phase A is the expected_update_seq linearization point under workspace_git_lock.
module merge_gate {
  val MAX_SEQ: int = 2
  val MAX_MERGE_ID: int = 2
  val MAX_EXTERNAL_ADVANCES: int = 2

  // Persistent SQLite state
  var companyStatus: str
  var pathKind: str
  var taskStatus: str
  var latestUpdateSeq: int
  var workerSeenSeq: int
  var pendingMergeId: int
  var rollbackMergeId: int
  var revertedRecorded: bool
  var proposalStatus: str
  var proposalFulfillment: str
  var proposalPinnedSeq: int
  var proposalPinnedSha: int

  // Persistent bare Git state (refs/heads/main)
  var externalAdvanceCount: int
  var gitMergedId: int
  var gitMergedSha: int
  var gitRevertCount: int

  // Volatile process state (wiped on Phase C commit and on ServerCrash)
  var inflightPhase: str
  var inflightSha: int
  var inflightSeq: int
  var nextMergeId: int

  // Trace step descriptor for live MBT replay
  var lastOp: { kind: str, detail: str }

  action init = {
    nondet pk = oneOf(Set("normal", "protected"))
    all {
      companyStatus' = "active",
      pathKind' = pk,
      taskStatus' = "running",
      latestUpdateSeq' = 0,
      workerSeenSeq' = 0,
      pendingMergeId' = 0,
      rollbackMergeId' = 0,
      revertedRecorded' = false,
      proposalStatus' = "none",
      proposalFulfillment' = "none",
      proposalPinnedSeq' = 0,
      proposalPinnedSha' = 0,
      externalAdvanceCount' = 0,
      gitMergedId' = 0,
      gitMergedSha' = 0,
      gitRevertCount' = 0,
      inflightPhase' = "idle",
      inflightSha' = 0,
      inflightSeq' = 0,
      nextMergeId' = 1,
      lastOp' = { kind: "init", detail: pk },
    }
  }

  action founderSteer: bool = all {
    Set("running", "blocked_proposal", "queued").contains(taskStatus),
    inflightPhase == "idle",
    latestUpdateSeq < MAX_SEQ,
    latestUpdateSeq' = latestUpdateSeq + 1,
    lastOp' = { kind: "founder_steer", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightPhase' = inflightPhase,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action externalMainAdvance: bool = all {
    inflightPhase == "idle",
    externalAdvanceCount < MAX_EXTERNAL_ADVANCES,
    externalAdvanceCount' = externalAdvanceCount + 1,
    lastOp' = { kind: "external_main_advance", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightPhase' = inflightPhase,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action workerReclaimQueued: bool = all {
    companyStatus == "active",
    taskStatus == "queued",
    inflightPhase == "idle",
    pendingMergeId == 0,
    proposalStatus != "pending",
    proposalFulfillment != "pending",
    taskStatus' = "running",
    workerSeenSeq' = latestUpdateSeq,
    lastOp' = { kind: "worker_reclaim_queued", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    latestUpdateSeq' = latestUpdateSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightPhase' = inflightPhase,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action normalStaleReject: bool = all {
    companyStatus == "active",
    taskStatus == "running",
    inflightPhase == "idle",
    pendingMergeId == 0,
    workerSeenSeq != latestUpdateSeq,
    workerSeenSeq' = latestUpdateSeq,
    lastOp' = { kind: "normal_stale_reject", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightPhase' = inflightPhase,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action workerSubmitOpenProposal: bool = all {
    companyStatus == "active",
    taskStatus == "running",
    pathKind == "protected",
    inflightPhase == "idle",
    pendingMergeId == 0,
    proposalStatus != "pending",
    proposalPinnedSha < MAX_MERGE_ID,
    workerSeenSeq == latestUpdateSeq,
    taskStatus' = "blocked_proposal",
    proposalStatus' = "pending",
    proposalFulfillment' = "none",
    proposalPinnedSha' = proposalPinnedSha + 1,
    proposalPinnedSeq' = workerSeenSeq,
    lastOp' = { kind: "worker_submit_open_proposal", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightPhase' = inflightPhase,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action founderRejectProposal: bool = all {
    proposalStatus == "pending",
    taskStatus == "blocked_proposal",
    inflightPhase == "idle",
    pendingMergeId == 0,
    proposalStatus' = "rejected",
    taskStatus' = "cancelled",
    lastOp' = { kind: "founder_reject_proposal", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightPhase' = inflightPhase,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action normalPhaseA: bool = all {
    companyStatus == "active",
    taskStatus == "running",
    pathKind == "normal",
    inflightPhase == "idle",
    pendingMergeId == 0,
    gitMergedId == 0,
    nextMergeId <= MAX_MERGE_ID,
    workerSeenSeq == latestUpdateSeq,
    pendingMergeId' = nextMergeId,
    nextMergeId' = nextMergeId + 1,
    inflightPhase' = "phase_a_done",
    inflightSha' = 1,
    inflightSeq' = workerSeenSeq,
    lastOp' = { kind: "normal_phase_a", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
  }

  action founderApproveGatedPhaseA: bool = all {
    companyStatus == "active",
    taskStatus == "blocked_proposal",
    proposalStatus == "pending",
    inflightPhase == "idle",
    pendingMergeId == 0,
    gitMergedId == 0,
    nextMergeId <= MAX_MERGE_ID,
    proposalPinnedSeq == latestUpdateSeq,
    proposalStatus' = "approved",
    proposalFulfillment' = "pending",
    pendingMergeId' = nextMergeId,
    nextMergeId' = nextMergeId + 1,
    inflightPhase' = "phase_a_done",
    inflightSha' = proposalPinnedSha,
    inflightSeq' = proposalPinnedSeq,
    lastOp' = { kind: "founder_approve_gated_phase_a", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
  }

  action founderApproveGatedStaleReject: bool = all {
    companyStatus == "active",
    taskStatus == "blocked_proposal",
    proposalStatus == "pending",
    inflightPhase == "idle",
    pendingMergeId == 0,
    proposalPinnedSeq != latestUpdateSeq,
    proposalStatus' = "approved",
    proposalFulfillment' = "failed",
    taskStatus' = "queued",
    lastOp' = { kind: "founder_approve_gated_stale_reject", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightPhase' = inflightPhase,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action phaseBGitMerge: bool = all {
    inflightPhase == "phase_a_done",
    pendingMergeId != 0,
    gitMergedId == 0,
    gitMergedId' = pendingMergeId,
    gitMergedSha' = inflightSha,
    inflightPhase' = "phase_b_done",
    lastOp' = { kind: "phase_b_git_merge", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitRevertCount' = gitRevertCount,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action phaseCSqliteCommit: bool = all {
    inflightPhase == "phase_b_done",
    pendingMergeId != 0,
    gitMergedId == pendingMergeId,
    taskStatus' = "done",
    rollbackMergeId' = pendingMergeId,
    pendingMergeId' = 0,
    proposalFulfillment' = if (proposalStatus == "approved") "completed" else proposalFulfillment,
    inflightPhase' = "idle",
    inflightSha' = 0,
    inflightSeq' = 0,
    lastOp' = { kind: "phase_c_sqlite_commit", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    nextMergeId' = nextMergeId,
  }

  action serverCrashAndRecover: bool = {
    val crashedAfterB = pendingMergeId != 0 and gitMergedId == pendingMergeId
    val crashedAfterA = pendingMergeId != 0 and gitMergedId == 0
    val orphanProp = crashedAfterA and proposalStatus == "approved" and proposalFulfillment == "pending"
    all {
      inflightPhase != "idle",
      inflightPhase' = "idle",
      inflightSha' = 0,
      inflightSeq' = 0,
      taskStatus' = if (crashedAfterB) "done" else if (crashedAfterA) "queued" else taskStatus,
      rollbackMergeId' = if (crashedAfterB) pendingMergeId else rollbackMergeId,
      pendingMergeId' = if (crashedAfterB or crashedAfterA) 0 else pendingMergeId,
      proposalFulfillment' =
        if (crashedAfterB and proposalStatus == "approved") "completed"
        else if (orphanProp) "failed"
        else proposalFulfillment,
      lastOp' = { kind: "server_crash_recover", detail: inflightPhase },
      companyStatus' = companyStatus,
      pathKind' = pathKind,
      latestUpdateSeq' = latestUpdateSeq,
      workerSeenSeq' = workerSeenSeq,
      revertedRecorded' = revertedRecorded,
      proposalStatus' = proposalStatus,
      proposalPinnedSeq' = proposalPinnedSeq,
      proposalPinnedSha' = proposalPinnedSha,
      externalAdvanceCount' = externalAdvanceCount,
      gitMergedId' = gitMergedId,
      gitMergedSha' = gitMergedSha,
      gitRevertCount' = gitRevertCount,
      nextMergeId' = nextMergeId,
    }
  }

  action undoGitStep: bool = all {
    taskStatus == "done",
    rollbackMergeId != 0,
    pendingMergeId == 0,
    not(revertedRecorded),
    inflightPhase == "idle",
    gitRevertCount' = if (gitRevertCount == 0) 1 else gitRevertCount,
    inflightPhase' = "undo_git_done",
    lastOp' = { kind: "undo_git_step", detail: if (gitRevertCount == 1) "reuse" else "create" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action undoSqliteCommit: bool = all {
    inflightPhase == "undo_git_done",
    gitRevertCount >= 1,
    revertedRecorded' = true,
    inflightPhase' = "idle",
    lastOp' = { kind: "undo_sqlite_commit", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action idempotentUndoReplay: bool = all {
    revertedRecorded,
    inflightPhase == "idle",
    lastOp' = { kind: "idempotent_undo_replay", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightPhase' = inflightPhase,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action pauseCompany: bool = all {
    companyStatus == "active",
    inflightPhase == "idle",
    companyStatus' = "paused",
    taskStatus' = if (taskStatus == "running") "queued" else taskStatus,
    lastOp' = { kind: "pause_company", detail: "" },
    pathKind' = pathKind,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightPhase' = inflightPhase,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action resumeCompany: bool = all {
    companyStatus == "paused",
    inflightPhase == "idle",
    companyStatus' = "active",
    lastOp' = { kind: "resume_company", detail: "" },
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    inflightPhase' = inflightPhase,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action step = any {
    founderSteer,
    externalMainAdvance,
    workerReclaimQueued,
    normalStaleReject,
    workerSubmitOpenProposal,
    founderRejectProposal,
    normalPhaseA,
    founderApproveGatedPhaseA,
    founderApproveGatedStaleReject,
    phaseBGitMerge,
    phaseCSqliteCommit,
    serverCrashAndRecover,
    undoGitStep,
    undoSqliteCommit,
    idempotentUndoReplay,
    pauseCompany,
    resumeCompany,
  }

  // ---- Deliberate Negative Mutant Steps ----
  action buggyApproveStalePhaseA: bool = all {
    companyStatus == "active",
    taskStatus == "blocked_proposal",
    proposalStatus == "pending",
    inflightPhase == "idle",
    pendingMergeId == 0,
    gitMergedId == 0,
    nextMergeId <= MAX_MERGE_ID,
    proposalStatus' = "approved",
    proposalFulfillment' = "pending",
    pendingMergeId' = nextMergeId,
    nextMergeId' = nextMergeId + 1,
    inflightPhase' = "phase_a_done",
    inflightSha' = proposalPinnedSha,
    inflightSeq' = proposalPinnedSeq,
    lastOp' = { kind: "buggy_stale_approve", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
  }

  action mutantStaleMergeStep = any {
    founderSteer,
    normalStaleReject,
    workerSubmitOpenProposal,
    buggyApproveStalePhaseA,
    phaseBGitMerge,
    phaseCSqliteCommit,
  }

  action buggyDoubleUndoGit: bool = all {
    taskStatus == "done",
    rollbackMergeId != 0,
    pendingMergeId == 0,
    not(revertedRecorded),
    inflightPhase == "idle",
    gitRevertCount < 2,
    gitRevertCount' = gitRevertCount + 1,
    inflightPhase' = "undo_git_done",
    lastOp' = { kind: "buggy_double_undo", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    taskStatus' = taskStatus,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    pendingMergeId' = pendingMergeId,
    rollbackMergeId' = rollbackMergeId,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalFulfillment' = proposalFulfillment,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    inflightSha' = inflightSha,
    inflightSeq' = inflightSeq,
    nextMergeId' = nextMergeId,
  }

  action mutantDoubleRevertStep = any {
    normalPhaseA,
    phaseBGitMerge,
    phaseCSqliteCommit,
    buggyDoubleUndoGit,
    serverCrashAndRecover,
    undoSqliteCommit,
  }

  action buggyFakeDoneRecover: bool = all {
    inflightPhase != "idle",
    inflightPhase' = "idle",
    inflightSha' = 0,
    inflightSeq' = 0,
    taskStatus' = if (pendingMergeId != 0) "done" else taskStatus,
    rollbackMergeId' = if (pendingMergeId != 0) pendingMergeId else rollbackMergeId,
    pendingMergeId' = 0,
    proposalFulfillment' =
      if (pendingMergeId != 0 and proposalStatus == "approved") "completed"
      else proposalFulfillment,
    lastOp' = { kind: "buggy_fake_done", detail: "" },
    companyStatus' = companyStatus,
    pathKind' = pathKind,
    latestUpdateSeq' = latestUpdateSeq,
    workerSeenSeq' = workerSeenSeq,
    revertedRecorded' = revertedRecorded,
    proposalStatus' = proposalStatus,
    proposalPinnedSeq' = proposalPinnedSeq,
    proposalPinnedSha' = proposalPinnedSha,
    externalAdvanceCount' = externalAdvanceCount,
    gitMergedId' = gitMergedId,
    gitMergedSha' = gitMergedSha,
    gitRevertCount' = gitRevertCount,
    nextMergeId' = nextMergeId,
  }

  action mutantFakeDoneRecoveryStep = any {
    normalPhaseA,
    workerSubmitOpenProposal,
    founderApproveGatedPhaseA,
    buggyFakeDoneRecover,
  }

  // ---- Non-Negotiable Safety Invariants (Zero Ghost Variables) ----
  val allInvariants: bool = all {
    Set("phase_a_done", "phase_b_done").contains(inflightPhase) implies
      (inflightSeq == latestUpdateSeq),
    (gitMergedId != 0 and pathKind == "protected") implies
      (proposalStatus == "approved" and proposalPinnedSha == gitMergedSha),
    (inflightPhase == "idle" and pendingMergeId == 0) implies
      ((taskStatus == "done") == (gitMergedId != 0)),
    rollbackMergeId != 0 implies (taskStatus == "done" and rollbackMergeId == gitMergedId),
    gitRevertCount <= 1,
    revertedRecorded implies (gitRevertCount == 1 and rollbackMergeId != 0),
    (inflightPhase == "idle" and pendingMergeId == 0) implies proposalFulfillment != "pending",
    Set("phase_a_done", "phase_b_done").contains(inflightPhase) == (pendingMergeId != 0),
  }

  // ---- Milestone Reachability Observations ----
  val reachedNormalMerged: bool =
    pathKind == "normal" and taskStatus == "done" and lastOp.kind == "phase_c_sqlite_commit"

  val reachedNormalStaleReject: bool =
    lastOp.kind == "normal_stale_reject"

  val reachedNormalPhaseACrashRecovery: bool =
    pathKind == "normal" and lastOp.kind == "server_crash_recover" and
      lastOp.detail == "phase_a_done" and taskStatus == "queued"

  val reachedGatedPhaseACrashRecovery: bool =
    pathKind == "protected" and lastOp.kind == "server_crash_recover" and
      lastOp.detail == "phase_a_done" and taskStatus == "queued" and
      proposalFulfillment == "failed"

  val reachedPhaseBCrashConvergence: bool =
    lastOp.kind == "server_crash_recover" and lastOp.detail == "phase_b_done" and taskStatus == "done"

  val reachedProtectedPhaseBCrashConvergence: bool =
    pathKind == "protected" and lastOp.kind == "server_crash_recover" and
      lastOp.detail == "phase_b_done" and taskStatus == "done" and
      proposalFulfillment == "completed"

  val reachedProtectedSecondRevisionMerged: bool =
    pathKind == "protected" and taskStatus == "done" and gitMergedSha == 2 and
      proposalFulfillment == "completed"

  val reachedUndoCrashRecoverStep: bool =
    lastOp.kind == "server_crash_recover" and lastOp.detail == "undo_git_done"

  val reachedPostCrashUndoRetry: bool =
    lastOp.kind == "undo_git_step" and lastOp.detail == "reuse"

  val reachedIdempotentUndoReplay: bool =
    revertedRecorded and gitRevertCount == 1 and lastOp.kind == "idempotent_undo_replay"

  val reachedProtectedApprovedMerged: bool =
    pathKind == "protected" and taskStatus == "done" and proposalFulfillment == "completed"

  val reachedStaleProposalRequeued: bool =
    lastOp.kind == "founder_approve_gated_stale_reject" and taskStatus == "queued"

  val reachedProtectedRejectedCancelled: bool =
    lastOp.kind == "founder_reject_proposal" and taskStatus == "cancelled"

  val reachedWorkerReclaimActive: bool =
    lastOp.kind == "worker_reclaim_queued" and companyStatus == "active"
}
