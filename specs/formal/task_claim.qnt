// Single-source Quint formal protocol model for Sourdough's Task Claim Keys & Owned Path Leases.
// Verified by scripts/verify_formal.py (50,000-sample Rust simulation, milestone observations,
// negative mutants) and replayed live via ephemeral ITF traces in test_task_claim_formal_mbt.py.
module task_claim {
  type TaskState = TNone | TActive | TDone | TCancelled

  val TASKS: Set[str] = Set("t1", "t2", "t3", "t4")
  val ROOT_TASKS: Set[str] = Set("t1", "t2", "t4")
  val CHILD_TASKS: Set[str] = Set("t2", "t3")
  val CLAIMS: Set[str] = Set("", "k1", "k2")
  val PATHS: Set[str] = Set("", "src", "src/a", "src/b")
  val EDIT_FILES: Set[str] = Set("src/a/f.py", "src/b/g.py", "docs/r.md")

  pure def pathCovers(owner: str, target: str): bool =
    if (owner == "") true
    else if (owner == "src") target == "src" or target == "src/a" or target == "src/b" or target == "src/a/f.py" or target == "src/b/g.py"
    else if (owner == "src/a") target == "src/a" or target == "src/a/f.py"
    else if (owner == "src/b") target == "src/b" or target == "src/b/g.py"
    else false

  pure def pathsOverlap(p1: str, p2: str): bool =
    if (p1 == "" or p2 == "") false
    else pathCovers(p1, p2) or pathCovers(p2, p1)

  pure def isAncestor(anc: str, desc: str, parents: str -> str): bool =
    if (anc == "" or desc == "" or anc == desc) false
    else if (parents.get(desc) == anc) true
    else if (parents.get(desc) != "" and parents.get(parents.get(desc)) == anc) true
    else false

  pure def related(a: str, b: str, parents: str -> str): bool =
    a == b or isAncestor(a, b, parents) or isAncestor(b, a, parents)

  var taskState: str -> TaskState
  var parentOf: str -> str
  var claimKey: str -> str
  var ownedPath: str -> str
  var mergedFiles: str -> Set[str]
  var foreignLeaseViolated: bool
  var lastOp: { kind: str, tid: str, pid: str, claim: str, path: str, outcome: str }

  action init = all {
    taskState' = TASKS.mapBy(_ => TNone),
    parentOf' = TASKS.mapBy(_ => ""),
    claimKey' = TASKS.mapBy(_ => ""),
    ownedPath' = TASKS.mapBy(_ => ""),
    mergedFiles' = TASKS.mapBy(_ => Set()),
    foreignLeaseViolated' = false,
    lastOp' = { kind: "init", tid: "", pid: "", claim: "", path: "", outcome: "ok" },
  }

  pure def hasActiveClaimConflict(ck: str, st: str -> TaskState, cks: str -> str): bool =
    ck != "" and TASKS.exists(t => st.get(t) == TActive and cks.get(t) == ck)

  pure def hasActivePathConflict(
    tid: str, pid: str, op: str, st: str -> TaskState, ops: str -> str, par: str -> str
  ): bool =
    op != "" and TASKS.exists(other => all {
      st.get(other) == TActive,
      other != tid,
      not(related(other, tid, par.set(tid, pid))),
      pathsOverlap(ops.get(other), op),
    })

  pure def hasActiveChild(tid: str, st: str -> TaskState, par: str -> str): bool =
    TASKS.exists(c => st.get(c) == TActive and par.get(c) == tid)

  pure def violatesForeignLease(
    tid: str, file: str, st: str -> TaskState, ops: str -> str, par: str -> str
  ): bool =
    TASKS.exists(other => all {
      st.get(other) == TActive,
      other != tid,
      not(isAncestor(other, tid, par)),
      ops.get(other) != "",
      pathCovers(ops.get(other), file),
    })

  action createTask(tid: str, pid: str, ck: str, op: str): bool = all {
    taskState.get(tid) == TNone,
    pid == "" or (pid != tid and taskState.get(pid) == TActive and parentOf.get(pid) == ""),
    if (hasActiveClaimConflict(ck, taskState, claimKey)) all {
      taskState' = taskState,
      parentOf' = parentOf,
      claimKey' = claimKey,
      ownedPath' = ownedPath,
      mergedFiles' = mergedFiles,
      foreignLeaseViolated' = foreignLeaseViolated,
      lastOp' = { kind: "create", tid: tid, pid: pid, claim: ck, path: op, outcome: "claim_conflict" },
    } else if (hasActivePathConflict(tid, pid, op, taskState, ownedPath, parentOf)) all {
      taskState' = taskState,
      parentOf' = parentOf,
      claimKey' = claimKey,
      ownedPath' = ownedPath,
      mergedFiles' = mergedFiles,
      foreignLeaseViolated' = foreignLeaseViolated,
      lastOp' = { kind: "create", tid: tid, pid: pid, claim: ck, path: op, outcome: "path_conflict" },
    } else all {
      taskState' = taskState.set(tid, TActive),
      parentOf' = parentOf.set(tid, pid),
      claimKey' = claimKey.set(tid, ck),
      ownedPath' = ownedPath.set(tid, op),
      mergedFiles' = mergedFiles,
      foreignLeaseViolated' = foreignLeaseViolated,
      lastOp' = { kind: "create", tid: tid, pid: pid, claim: ck, path: op, outcome: "created" },
    },
  }

  action submitMerge(tid: str, file: str): bool = all {
    taskState.get(tid) == TActive,
    not(hasActiveChild(tid, taskState, parentOf)),
    if (not(pathCovers(ownedPath.get(tid), file))) all {
      taskState' = taskState,
      parentOf' = parentOf,
      claimKey' = claimKey,
      ownedPath' = ownedPath,
      mergedFiles' = mergedFiles,
      foreignLeaseViolated' = foreignLeaseViolated,
      lastOp' = { kind: "merge", tid: tid, pid: "", claim: "", path: file, outcome: "out_of_scope" },
    } else if (violatesForeignLease(tid, file, taskState, ownedPath, parentOf)) all {
      taskState' = taskState,
      parentOf' = parentOf,
      claimKey' = claimKey,
      ownedPath' = ownedPath,
      mergedFiles' = mergedFiles,
      foreignLeaseViolated' = foreignLeaseViolated,
      lastOp' = { kind: "merge", tid: tid, pid: "", claim: "", path: file, outcome: "foreign_lease" },
    } else all {
      taskState' = taskState.set(tid, TDone),
      parentOf' = parentOf,
      claimKey' = claimKey,
      ownedPath' = ownedPath,
      mergedFiles' = mergedFiles.set(tid, mergedFiles.get(tid).union(Set(file))),
      foreignLeaseViolated' = (foreignLeaseViolated or violatesForeignLease(tid, file, taskState, ownedPath, parentOf)),
      lastOp' = { kind: "merge", tid: tid, pid: "", claim: "", path: file, outcome: "merged" },
    },
  }

  action cancelTask(tid: str): bool = all {
    taskState.get(tid) == TActive,
    not(hasActiveChild(tid, taskState, parentOf)),
    taskState' = taskState.set(tid, TCancelled),
    parentOf' = parentOf,
    claimKey' = claimKey,
    ownedPath' = ownedPath,
    mergedFiles' = mergedFiles,
    foreignLeaseViolated' = foreignLeaseViolated,
    lastOp' = { kind: "cancel", tid: tid, pid: "", claim: "", path: "", outcome: "cancelled" },
  }

  action step = any {
    nondet tid = ROOT_TASKS.oneOf()
    nondet ck = CLAIMS.oneOf()
    nondet op = PATHS.oneOf()
    createTask(tid, "", ck, op),
    nondet cid = CHILD_TASKS.oneOf()
    nondet ck = CLAIMS.oneOf()
    nondet op = PATHS.oneOf()
    createTask(cid, "t1", ck, op),
    nondet tid = TASKS.oneOf()
    nondet file = EDIT_FILES.oneOf()
    submitMerge(tid, file),
    nondet tid = TASKS.oneOf()
    cancelTask(tid),
  }

  // --- Safety invariants ---
  val invActiveClaimKeyUnique: bool = TASKS.forall(a => TASKS.forall(b =>
    (a != b and taskState.get(a) == TActive and taskState.get(b) == TActive and claimKey.get(a) != "")
      implies claimKey.get(a) != claimKey.get(b)
  ))

  val invActiveNonAncestorPathsDisjoint: bool = TASKS.forall(a => TASKS.forall(b =>
    (taskState.get(a) == TActive and taskState.get(b) == TActive and not(related(a, b, parentOf)))
      implies not(pathsOverlap(ownedPath.get(a), ownedPath.get(b)))
  ))

  val invMergedWithinOwnScope: bool = TASKS.forall(t =>
    mergedFiles.get(t).forall(f => pathCovers(ownedPath.get(t), f))
  )

  val invNoForeignLeaseViolation: bool = not(foreignLeaseViolated)

  val allInvariants: bool = all {
    invActiveClaimKeyUnique,
    invActiveNonAncestorPathsDisjoint,
    invMergedWithinOwnScope,
    invNoForeignLeaseViolation,
  }

  // --- Milestone observations ---
  val reachedDuplicateClaimDenied: bool = lastOp.kind == "create" and lastOp.outcome == "claim_conflict"
  val reachedOverlappingPathDenied: bool = lastOp.kind == "create" and lastOp.outcome == "path_conflict"
  val reachedParentChildSublease: bool =
    taskState.get("t1") == TActive and ownedPath.get("t1") == "src"
      and taskState.get("t2") == TActive and parentOf.get("t2") == "t1" and ownedPath.get("t2") == "src/a"
  val reachedOutOfScopeMergeDenied: bool = lastOp.kind == "merge" and lastOp.outcome == "out_of_scope"
  val reachedForeignLeaseMergeDenied: bool = lastOp.kind == "merge" and lastOp.outcome == "foreign_lease"
  val reachedReclaimAfterTerminal: bool =
    lastOp.kind == "create" and lastOp.outcome == "created" and lastOp.claim != ""
      and TASKS.exists(t => t != lastOp.tid and (taskState.get(t) == TDone or taskState.get(t) == TCancelled) and claimKey.get(t) == lastOp.claim)

  // --- Negative mutants (each MUST violate allInvariants) ---
  action mutantDuplicateClaimStep = any {
    step,
    nondet tid = ROOT_TASKS.oneOf()
    nondet ck = Set("k1", "k2").oneOf()
    all {
      taskState.get(tid) == TNone,
      hasActiveClaimConflict(ck, taskState, claimKey),
      taskState' = taskState.set(tid, TActive),
      parentOf' = parentOf.set(tid, ""),
      claimKey' = claimKey.set(tid, ck),
      ownedPath' = ownedPath.set(tid, ""),
      mergedFiles' = mergedFiles,
      foreignLeaseViolated' = foreignLeaseViolated,
      lastOp' = { kind: "mutant_claim", tid: tid, pid: "", claim: ck, path: "", outcome: "bug" },
    },
  }

  action mutantOverlappingPathsStep = any {
    step,
    nondet tid = ROOT_TASKS.oneOf()
    nondet op = Set("src", "src/a", "src/b").oneOf()
    all {
      taskState.get(tid) == TNone,
      hasActivePathConflict(tid, "", op, taskState, ownedPath, parentOf),
      taskState' = taskState.set(tid, TActive),
      parentOf' = parentOf.set(tid, ""),
      claimKey' = claimKey.set(tid, ""),
      ownedPath' = ownedPath.set(tid, op),
      mergedFiles' = mergedFiles,
      foreignLeaseViolated' = foreignLeaseViolated,
      lastOp' = { kind: "mutant_path", tid: tid, pid: "", claim: "", path: op, outcome: "bug" },
    },
  }

  action mutantOutOfScopeMergeStep = any {
    step,
    nondet tid = TASKS.oneOf()
    nondet file = EDIT_FILES.oneOf()
    all {
      taskState.get(tid) == TActive,
      not(hasActiveChild(tid, taskState, parentOf)),
      not(pathCovers(ownedPath.get(tid), file)),
      taskState' = taskState.set(tid, TDone),
      parentOf' = parentOf,
      claimKey' = claimKey,
      ownedPath' = ownedPath,
      mergedFiles' = mergedFiles.set(tid, mergedFiles.get(tid).union(Set(file))),
      foreignLeaseViolated' = foreignLeaseViolated,
      lastOp' = { kind: "mutant_scope", tid: tid, pid: "", claim: "", path: file, outcome: "bug" },
    },
  }

  action mutantForeignLeaseMergeStep = any {
    step,
    nondet tid = TASKS.oneOf()
    nondet file = EDIT_FILES.oneOf()
    all {
      taskState.get(tid) == TActive,
      not(hasActiveChild(tid, taskState, parentOf)),
      pathCovers(ownedPath.get(tid), file),
      violatesForeignLease(tid, file, taskState, ownedPath, parentOf),
      taskState' = taskState.set(tid, TDone),
      parentOf' = parentOf,
      claimKey' = claimKey,
      ownedPath' = ownedPath,
      mergedFiles' = mergedFiles.set(tid, mergedFiles.get(tid).union(Set(file))),
      foreignLeaseViolated' = (foreignLeaseViolated or violatesForeignLease(tid, file, taskState, ownedPath, parentOf)),
      lastOp' = { kind: "mutant_foreign_lease", tid: tid, pid: "", claim: "", path: file, outcome: "bug" },
    },
  }
}
