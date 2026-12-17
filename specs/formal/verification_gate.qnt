// Single-source Quint formal protocol model for Sourdough's Verification Gate:
// Dual-Plane Workspaces (company + attached_git), multi-Changeset (0..N per Work),
// 3-step CAS merge & crash convergence, clean-room audit auto-convergence,
// 3-Plane Memory isolation, no_op & no_observable_effect guards, and idempotent [Undo].
module verification_gate {
  type WorkStatus = WRunning | WWaitingAudit | WBlockedProposal | WDone | WNoOp | WCancelled
  type ChangesetStatus =
    | CNone | CPendingAudit | CPendingProposal | CMerging | CMerged | CRejected | CReverted

  type State = {
    companyStatus: str,
    workStatus: WorkStatus,
    latestSeq: int,
    authorSeenSeq: int,
    proposalPinnedRev: int,
    hasLedgerEffect: bool,
    dirtyWs: str -> bool,
    c2MemOwner: str,
    csStatus: str -> ChangesetStatus,
    csCheckedRev: str -> int,
    csAuditedRev: str -> int,
    csAuditor: str -> str,
    csPendingMerge: str -> bool,
    csRevertCount: str -> int,
    auditRounds: int,
    extAuditPending: bool,
    extAuditSeq: int,
    extAuditAuditor: str,
    extProposalPending: bool,
    extProposalSeq: int,
    wsMainRev: str -> int,
    wsLandedPending: str -> bool,
    tripped: Set[str],
    obs: Set[str],
    lastOp: { kind: str, target: str, outcome: str },
  }

  val CHANGESETS: Set[str] = Set("c1", "c2")
  val AUTHOR: str = "a1"
  val PEER_AUDITOR: str = "a2"
  val MAX_AUDIT_ROUNDS: int = 1

  pure def workspaceOf(c: str): str = if (c == "c1") "attached" else "company"
  pure def anyDirty(d: str -> bool): bool = d.get("attached") or d.get("company")
  pure def mergedCount(cs: str -> ChangesetStatus): int =
    CHANGESETS.fold(0, (acc, c) => if (cs.get(c) == CMerged or cs.get(c) == CReverted) acc + 1 else acc)

  var st: State

  action init = all {
    st' = {
      companyStatus: "active",
      workStatus: WRunning,
      latestSeq: 0,
      authorSeenSeq: 0,
      proposalPinnedRev: 0,
      hasLedgerEffect: false,
      dirtyWs: Map("attached" -> false, "company" -> false),
      c2MemOwner: "a1",
      csStatus: Map("c1" -> CNone, "c2" -> CNone),
      csCheckedRev: Map("c1" -> 0, "c2" -> 0),
      csAuditedRev: Map("c1" -> 0, "c2" -> 0),
      csAuditor: Map("c1" -> "none", "c2" -> "none"),
      csPendingMerge: Map("c1" -> false, "c2" -> false),
      csRevertCount: Map("c1" -> 0, "c2" -> 0),
      auditRounds: 0,
      extAuditPending: false,
      extAuditSeq: 0,
      extAuditAuditor: "none",
      extProposalPending: false,
      extProposalSeq: 0,
      wsMainRev: Map("attached" -> 1, "company" -> 1),
      wsLandedPending: Map("attached" -> false, "company" -> false),
      tripped: Set(),
      obs: Set(),
      lastOp: { kind: "init", target: "", outcome: "" },
    }
  }

  action authorDirtyWorkspace(ws: str): bool = all {
    st.companyStatus == "active",
    st.workStatus == WRunning,
    not(st.dirtyWs.get(ws)),
    st' = {
      ...st,
      dirtyWs: st.dirtyWs.set(ws, true),
      c2MemOwner: if (ws == "company") AUTHOR else st.c2MemOwner,
      lastOp: { kind: "dirty_ws", target: ws, outcome: "" },
    },
  }

  action authorRecordLedgerEffect: bool = all {
    st.companyStatus == "active",
    st.workStatus == WRunning,
    not(st.hasLedgerEffect),
    st' = { ...st, hasLedgerEffect: true, lastOp: { kind: "ledger_effect", target: "w1", outcome: "" } },
  }

  action arriveWorkUpdate: bool = all {
    st.latestSeq < 2,
    st' = { ...st, latestSeq: st.latestSeq + 1, lastOp: { kind: "work_update", target: "w1", outcome: "" } },
  }

  // Author rejects stale_context when expected_update_seq < latest_update_seq, then syncs authorSeenSeq
  action rejectStaleSeqAndSync: bool = all {
    st.companyStatus == "active",
    st.workStatus == WRunning,
    st.authorSeenSeq < st.latestSeq,
    st' = {
      ...st,
      authorSeenSeq: st.latestSeq,
      obs: st.obs.union(Set("stale_seq_rejected")),
      lastOp: { kind: "stale_seq_reject", target: "w1", outcome: "stale_context" },
    },
  }

  // Clean-room audit may perform policy-allowed external read-only check (never external_write)
  action auditExternalReadVerify: bool = all {
    st.companyStatus == "active",
    st.workStatus == WWaitingAudit,
    st.csStatus.get("c1") == CPendingAudit or st.extAuditPending,
    st' = {
      ...st,
      obs: st.obs.union(Set("audit_read_allowed")),
      lastOp: {
        kind: "audit_read_check",
        target: if (st.extAuditPending) "ext" else "c1",
        outcome: "ok",
      },
    },
  }

  // Policy-enabled zero-diff external-action complete clears through Tier-1 clean-room audit
  action submitExternalCompleteForAuditOrProposal: bool = {
    val overLimit = st.auditRounds >= MAX_AUDIT_ROUNDS
    all {
      st.companyStatus == "active",
      st.workStatus == WRunning,
      st.authorSeenSeq == st.latestSeq,
      not(anyDirty(st.dirtyWs)),
      mergedCount(st.csStatus) == 0,
      st.hasLedgerEffect,
      not(st.extAuditPending),
      not(st.extProposalPending),
      st' = {
        ...st,
        extAuditPending: not(overLimit),
        extAuditSeq: if (overLimit) st.extAuditSeq else st.latestSeq,
        extProposalPending: overLimit,
        extProposalSeq: if (overLimit) st.latestSeq else st.extProposalSeq,
        workStatus: if (overLimit) WBlockedProposal else WWaitingAudit,
        obs: if (overLimit) st.obs.union(Set("ext_audit_limit_escalated")) else st.obs,
        lastOp: {
          kind: "submit_external_audit",
          target: "w1",
          outcome: if (overLimit) "proposal" else "audit",
        },
      },
    }
  }

  action peerAuditExternalApprove: bool = {
    val stale = st.latestSeq != st.extAuditSeq
    all {
      st.companyStatus == "active",
      st.workStatus == WWaitingAudit,
      st.extAuditPending,
      st' = {
        ...st,
        extAuditPending: false,
        extAuditAuditor: if (stale) st.extAuditAuditor else PEER_AUDITOR,
        workStatus: if (stale) WRunning else WDone,
        obs: st.obs.union(if (stale) Set("ext_audit_stale_requeued") else Set("ext_audit_approved")),
        lastOp: {
          kind: "ext_audit_approve",
          target: "w1",
          outcome: if (stale) "stale_requeued" else "approved",
        },
      },
    }
  }

  action peerAuditExternalChangesRequested: bool = all {
    st.companyStatus == "active",
    st.workStatus == WWaitingAudit,
    st.extAuditPending,
    st' = {
      ...st,
      extAuditPending: false,
      auditRounds: st.auditRounds + 1,
      workStatus: WRunning,
      obs: st.obs.union(Set("ext_audit_reworked")),
      lastOp: { kind: "ext_audit_changes_requested", target: "w1", outcome: "changes_requested" },
    },
  }

  action founderResolveExternalProposal: bool = {
    val staleSeq = st.latestSeq != st.extProposalSeq
    all {
      st.companyStatus == "active",
      st.workStatus == WBlockedProposal,
      st.extProposalPending,
      st' = {
        ...st,
        extProposalPending: false,
        extAuditAuditor: if (staleSeq) st.extAuditAuditor else "founder",
        workStatus: if (staleSeq) WRunning else WDone,
        obs: st.obs.union(
          if (staleSeq) Set("ext_proposal_stale_refused") else Set("ext_proposal_approved_done")
        ),
        lastOp: {
          kind: "founder_resolve_ext_proposal",
          target: "w1",
          outcome: if (staleSeq) "stale_requeued" else "approved",
        },
      },
    }
  }

  // Founder resolves Tier-2 Proposal pinned strictly to proposalPinnedRev (stale SHA refused -> requeued)
  action founderResolveC1Proposal(staleBase: bool): bool = all {
    st.companyStatus == "active",
    st.workStatus == WBlockedProposal,
    st.csStatus.get("c1") == CPendingProposal,
    st.proposalPinnedRev == st.csCheckedRev.get("c1"),
    st' = {
      ...st,
      csAuditor: if (staleBase) st.csAuditor else st.csAuditor.set("c1", "founder"),
      csAuditedRev: if (staleBase) st.csAuditedRev else st.csAuditedRev.set("c1", st.proposalPinnedRev),
      csStatus: st.csStatus.set("c1", if (staleBase) CRejected else CMerging),
      csPendingMerge: st.csPendingMerge.set("c1", not(staleBase)),
      workStatus: if (staleBase) WRunning else WWaitingAudit,
      obs: st.obs.union(if (staleBase) Set("proposal_stale_refused") else Set("proposal_approved_landed")),
      lastOp: { kind: "founder_resolve_proposal", target: "c1", outcome: if (staleBase) "stale_requeued" else "approved" },
    },
  }

  action denyCrossAgentMemoryAttempt: bool = all {
    st.companyStatus == "active",
    st.workStatus == WRunning,
    st' = { ...st, obs: st.obs.union(Set("cross_mem_denied")), lastOp: { kind: "deny_cross_mem", target: "c2", outcome: "403" } },
  }

  action submitC1ForAuditOrProposal: bool = {
    val overLimit = st.auditRounds >= MAX_AUDIT_ROUNDS
    val nextRev = st.csCheckedRev.get("c1") + 1
    all {
      st.companyStatus == "active",
      st.workStatus == WRunning,
      st.authorSeenSeq == st.latestSeq,
      st.dirtyWs.get("attached"),
      st.csStatus.get("c1") == CNone or st.csStatus.get("c1") == CRejected,
      st' = {
        ...st,
        csCheckedRev: st.csCheckedRev.set("c1", nextRev),
        proposalPinnedRev: if (overLimit) nextRev else st.proposalPinnedRev,
        csStatus: st.csStatus.set("c1", if (overLimit) CPendingProposal else CPendingAudit),
        workStatus: if (overLimit) WBlockedProposal else WWaitingAudit,
        obs: if (overLimit) st.obs.union(Set("audit_limit_escalated")) else st.obs,
        lastOp: { kind: "submit_c1", target: "c1", outcome: if (overLimit) "proposal" else "audit" },
      },
    }
  }

  action peerAuditApproveAutoConverge: bool = all {
    st.companyStatus == "active",
    st.workStatus == WWaitingAudit,
    st.csStatus.get("c1") == CPendingAudit,
    not(st.csPendingMerge.get("c1")),
    st' = {
      ...st,
      csAuditor: st.csAuditor.set("c1", PEER_AUDITOR),
      csAuditedRev: st.csAuditedRev.set("c1", st.csCheckedRev.get("c1")),
      csStatus: st.csStatus.set("c1", CMerging),
      csPendingMerge: st.csPendingMerge.set("c1", true),
      obs: st.obs.union(Set("audit_auto_converged")),
      lastOp: { kind: "audit_approve_auto_merge", target: "c1", outcome: "approved" },
    },
  }

  action peerAuditChangesRequested: bool = all {
    st.companyStatus == "active",
    st.workStatus == WWaitingAudit,
    st.csStatus.get("c1") == CPendingAudit,
    st' = {
      ...st,
      csStatus: st.csStatus.set("c1", CRejected),
      auditRounds: st.auditRounds + 1,
      workStatus: WRunning,
      obs: st.obs.union(Set("audit_reworked")),
      lastOp: { kind: "audit_changes_requested", target: "c1", outcome: "changes_requested" },
    },
  }

  action submitC2CheckpointPhaseA: bool = all {
    st.companyStatus == "active",
    st.workStatus == WRunning,
    st.authorSeenSeq == st.latestSeq,
    st.dirtyWs.get("company"),
    st.c2MemOwner == AUTHOR,
    st.csStatus.get("c2") == CNone,
    not(st.csPendingMerge.get("c2")),
    st' = {
      ...st,
      csCheckedRev: st.csCheckedRev.set("c2", 1),
      csStatus: st.csStatus.set("c2", CMerging),
      csPendingMerge: st.csPendingMerge.set("c2", true),
      lastOp: { kind: "submit_c2_phase_a", target: "c2", outcome: "" },
    },
  }

  action mergePhaseBGitCas(c: str): bool = {
    val ws = workspaceOf(c)
    all {
      st.companyStatus == "active",
      st.csStatus.get(c) == CMerging,
      st.csPendingMerge.get(c),
      not(st.wsLandedPending.get(ws)),
      st' = {
        ...st,
        wsMainRev: st.wsMainRev.set(ws, st.wsMainRev.get(ws) + 1),
        wsLandedPending: st.wsLandedPending.set(ws, true),
        lastOp: { kind: "merge_phase_b", target: c, outcome: ws },
      },
    }
  }

  action mergePhaseCCommit(c: str): bool = {
    val ws = workspaceOf(c)
    val nextCs = st.csStatus.set(c, CMerged)
    all {
      st.csStatus.get(c) == CMerging,
      st.csPendingMerge.get(c),
      st.wsLandedPending.get(ws),
      st' = {
        ...st,
        csStatus: nextCs,
        csPendingMerge: st.csPendingMerge.set(c, false),
        wsLandedPending: st.wsLandedPending.set(ws, false),
        dirtyWs: st.dirtyWs.set(ws, false),
        workStatus: if (st.workStatus == WWaitingAudit) WRunning else st.workStatus,
        obs: if (mergedCount(nextCs) >= 2) st.obs.union(Set("multi_changeset")) else st.obs,
        lastOp: { kind: "merge_phase_c", target: c, outcome: "merged" },
      },
    }
  }

  action crashAndRecoverMerge(c: str): bool = {
    val ws = workspaceOf(c)
    val landed = st.wsLandedPending.get(ws)
    val nextCs = st.csStatus.set(c, if (landed) CMerged else CRejected)
    val addObs =
      (if (landed) Set("phase_b_converged") else Set("phase_a_rolled_back"))
      .union(if (mergedCount(nextCs) >= 2) Set("multi_changeset") else Set())
    all {
      st.csStatus.get(c) == CMerging,
      st.csPendingMerge.get(c),
      st' = {
        ...st,
        csStatus: nextCs,
        csPendingMerge: st.csPendingMerge.set(c, false),
        wsLandedPending: st.wsLandedPending.set(ws, false),
        dirtyWs: if (landed) st.dirtyWs.set(ws, false) else st.dirtyWs,
        workStatus: if (st.workStatus == WWaitingAudit) WRunning else st.workStatus,
        obs: st.obs.union(addObs),
        lastOp: { kind: "crash_recover_merge", target: c, outcome: if (landed) "converged" else "rolled_back" },
      },
    }
  }

  action completeWorkDone: bool = {
    val ledgerOnly = mergedCount(st.csStatus) == 0 and st.hasLedgerEffect
    all {
      st.companyStatus == "active",
      st.workStatus == WRunning,
      not(anyDirty(st.dirtyWs)),
      mergedCount(st.csStatus) > 0 or st.hasLedgerEffect,
      st' = {
        ...st,
        workStatus: WDone,
        obs: if (ledgerOnly) st.obs.union(Set("ledger_only_done")) else st.obs,
        lastOp: { kind: "complete_done", target: "w1", outcome: if (ledgerOnly) "ledger_only" else "with_changesets" },
      },
    }
  }

  action completeWorkNoOp: bool = all {
    st.companyStatus == "active",
    st.workStatus == WRunning,
    not(anyDirty(st.dirtyWs)),
    st' = { ...st, workStatus: WNoOp, obs: st.obs.union(Set("clean_no_op")), lastOp: { kind: "complete_no_op", target: "w1", outcome: "no_op" } },
  }

  action undoChangeset(c: str): bool = {
    val alreadyUndone = st.csStatus.get(c) == CReverted
    all {
      st.csStatus.get(c) == CMerged or alreadyUndone,
      st' = {
        ...st,
        csStatus: st.csStatus.set(c, CReverted),
        csRevertCount: if (alreadyUndone) st.csRevertCount else st.csRevertCount.set(c, st.csRevertCount.get(c) + 1),
        obs: if (alreadyUndone) st.obs.union(Set("idempotent_undo")) else st.obs,
        lastOp: { kind: "undo_changeset", target: c, outcome: if (alreadyUndone) "replay" else "reverted" },
      },
    }
  }

  action pauseCompany: bool = all {
    st.companyStatus == "active",
    st' = { ...st, companyStatus: "paused", lastOp: { kind: "pause_company", target: "", outcome: "" } },
  }

  action resumeCompany: bool = all {
    st.companyStatus == "paused",
    st' = { ...st, companyStatus: "active", lastOp: { kind: "resume_company", target: "", outcome: "" } },
  }

  action step = any {
    { nondet ws = oneOf(Set("attached", "company")); authorDirtyWorkspace(ws) },
    authorRecordLedgerEffect,
    arriveWorkUpdate,
    rejectStaleSeqAndSync,
    auditExternalReadVerify,
    submitExternalCompleteForAuditOrProposal,
    peerAuditExternalApprove,
    peerAuditExternalChangesRequested,
    founderResolveExternalProposal,
    { nondet stale = oneOf(Set(true, false)); founderResolveC1Proposal(stale) },
    denyCrossAgentMemoryAttempt,
    submitC1ForAuditOrProposal,
    peerAuditApproveAutoConverge,
    peerAuditChangesRequested,
    submitC2CheckpointPhaseA,
    { nondet c = oneOf(CHANGESETS); mergePhaseBGitCas(c) },
    { nondet c = oneOf(CHANGESETS); mergePhaseCCommit(c) },
    { nondet c = oneOf(CHANGESETS); crashAndRecoverMerge(c) },
    completeWorkDone,
    completeWorkNoOp,
    { nondet c = oneOf(CHANGESETS); undoChangeset(c) },
    pauseCompany,
    resumeCompany,
  }

  // ---- Deliberate Negative Mutant Steps (Anti-Gaming Gate) ----
  action mutantCrossAgentMemoryWriteStep = any {
    authorDirtyWorkspace("company"),
    all {
      st.companyStatus == "active", st.workStatus == WRunning, st.csStatus.get("c2") == CNone,
      st' = { ...st, c2MemOwner: PEER_AUDITOR, csStatus: st.csStatus.set("c2", CMerged), tripped: st.tripped.union(Set("cross_mem")) },
    },
  }

  action mutantStaleAuditAutoConvergeStep = any {
    authorDirtyWorkspace("attached"),
    submitC1ForAuditOrProposal,
    all {
      st.companyStatus == "active", st.workStatus == WWaitingAudit, st.csStatus.get("c1") == CPendingAudit,
      st' = { ...st, csAuditor: st.csAuditor.set("c1", AUTHOR), csAuditedRev: st.csAuditedRev.set("c1", st.csCheckedRev.get("c1") - 1),
              csStatus: st.csStatus.set("c1", CMerging), csPendingMerge: st.csPendingMerge.set("c1", true) },
    },
  }

  action mutantNoOpDropsDirtyDiffStep = any {
    authorDirtyWorkspace("attached"),
    all {
      st.companyStatus == "active", st.workStatus == WRunning, anyDirty(st.dirtyWs),
      st' = { ...st, workStatus: WNoOp },
    },
  }

  action mutantEmptyDoneWithoutEffectStep = all {
    st.companyStatus == "active", st.workStatus == WRunning, mergedCount(st.csStatus) == 0, not(st.hasLedgerEffect),
    st' = { ...st, workStatus: WDone },
  }

  action mutantStaleSeqMergeStep = any {
    authorDirtyWorkspace("company"),
    arriveWorkUpdate,
    all {
      st.companyStatus == "active", st.workStatus == WRunning, st.authorSeenSeq < st.latestSeq,
      st.dirtyWs.get("company"), st.csStatus.get("c2") == CNone,
      st' = { ...st, csStatus: st.csStatus.set("c2", CMerging), csPendingMerge: st.csPendingMerge.set("c2", true),
              tripped: st.tripped.union(Set("stale_seq_merge")) },
    },
  }

  action mutantAuditExternalWriteStep = any {
    authorDirtyWorkspace("attached"),
    submitC1ForAuditOrProposal,
    all {
      st.companyStatus == "active", st.workStatus == WWaitingAudit, st.csStatus.get("c1") == CPendingAudit,
      st' = { ...st, tripped: st.tripped.union(Set("audit_external_write")) },
    },
  }

  action mutantSelfAuditExternalWorkStep = any {
    authorRecordLedgerEffect,
    submitExternalCompleteForAuditOrProposal,
    all {
      st.companyStatus == "active", st.workStatus == WWaitingAudit, st.extAuditPending,
      st' = { ...st, extAuditPending: false, extAuditAuditor: AUTHOR, workStatus: WDone },
    },
  }

  // ---- Non-Negotiable Safety Invariants ----
  val allInvariants: bool = all {
    st.tripped.size() == 0,
    (st.csStatus.get("c2") == CMerged or st.csStatus.get("c2") == CReverted) implies st.c2MemOwner == AUTHOR,
    (st.csStatus.get("c1") == CMerging or st.csStatus.get("c1") == CMerged or st.csStatus.get("c1") == CReverted)
      implies ((st.csAuditor.get("c1") == PEER_AUDITOR or st.csAuditor.get("c1") == "founder") and st.csAuditedRev.get("c1") == st.csCheckedRev.get("c1")),
    not(st.extAuditPending and st.csStatus.get("c1") == CPendingAudit),
    not(st.extProposalPending and st.csStatus.get("c1") == CPendingProposal),
    st.extAuditAuditor != AUTHOR,
    (st.obs.contains("ext_audit_approved") or st.obs.contains("ext_proposal_approved_done"))
      implies (st.extAuditAuditor == PEER_AUDITOR or st.extAuditAuditor == "founder"),
    st.extAuditPending implies st.workStatus == WWaitingAudit,
    st.extProposalPending implies st.workStatus == WBlockedProposal,
    st.workStatus == WNoOp implies not(anyDirty(st.dirtyWs)),
    st.workStatus == WDone implies (mergedCount(st.csStatus) > 0 or st.hasLedgerEffect),
    CHANGESETS.forall(c => st.csRevertCount.get(c) <= 1),
    CHANGESETS.forall(c => (st.csStatus.get(c) == CReverted) == (st.csRevertCount.get(c) == 1)),
    CHANGESETS.forall(c => st.csPendingMerge.get(c) == (st.csStatus.get(c) == CMerging)),
  }

  // ---- Milestone Reachability Observations ----
  val reachedMultiChangesetSameWork: bool = st.obs.contains("multi_changeset")
  val reachedAuditAutoConvergedMerge: bool = st.obs.contains("audit_auto_converged") and st.csStatus.get("c1") == CMerged
  val reachedAuditChangesRequestedThenReworked: bool = st.obs.contains("audit_reworked")
  val reachedAuditRoundLimitEscalatedProposal: bool = st.obs.contains("audit_limit_escalated")
  val reachedLedgerOnlyDoneWithoutChangeset: bool = st.obs.contains("ledger_only_done")
  val reachedCleanNoOpTerminal: bool = st.obs.contains("clean_no_op")
  val reachedPhaseBCrashConverged: bool = st.obs.contains("phase_b_converged")
  val reachedPhaseACrashRolledBack: bool = st.obs.contains("phase_a_rolled_back")
  val reachedIdempotentChangesetUndo: bool = st.obs.contains("idempotent_undo")
  val reachedCrossAgentMemoryDenied: bool = st.obs.contains("cross_mem_denied")
  val reachedStaleSeqSubmitRejected: bool = st.obs.contains("stale_seq_rejected")
  val reachedProposalApprovedLanded: bool = st.obs.contains("proposal_approved_landed")
  val reachedProposalStaleShaRefused: bool = st.obs.contains("proposal_stale_refused")
  val reachedAuditReadAllowed: bool = st.obs.contains("audit_read_allowed")
  val reachedExternalAuditApproved: bool = st.obs.contains("ext_audit_approved") and st.workStatus == WDone
  val reachedExternalAuditChangesRequested: bool = st.obs.contains("ext_audit_reworked")
  val reachedExternalAuditLimitEscalated: bool = st.obs.contains("ext_audit_limit_escalated")
  val reachedExternalProposalApprovedDone: bool = st.obs.contains("ext_proposal_approved_done") and st.workStatus == WDone
  val reachedExternalProposalStaleSeqRefused: bool = st.obs.contains("ext_proposal_stale_refused")
}
