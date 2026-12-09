import { Button, EmptyResult, Notice } from "@openboa/yogurt";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useMemo, useState } from "react";
import { AdminApiError } from "../../api/client";
import type {
  AgentItem,
  ApprovalItem,
  BriefingItem,
  DecisionsMode,
  OutboxItem,
  RepoBranchItem,
  WorkItem,
} from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { useWindowEvent } from "../../state/browserSync";
import { approveWorkProposal, useCompany } from "../../state/companyStore";
import {
  countBoardDecisions,
  extractWorkBranch,
  getBoardOpenElicitations,
  humanActorName,
  isBoardEscalatedWork,
} from "../../state/format";
import { APPROVALS_QUERY_ROOT, approvalsQueryKey } from "../../state/queryKeys";
import { BriefingDossier } from "./BriefingDossier";
import { DecisionDossier } from "./DecisionDossier";
import { DecisionQueue } from "./DecisionQueue";
import type { InboxEntry } from "./types";

interface EntryDraftFields {
  replyDraft: string;
  feedbackOpen: boolean;
  feedbackDraft: string;
  approvalNote: string;
  conflictHint: string | null;
}

interface EntryDraftState extends EntryDraftFields {
  entryId: string | null;
}

interface DecideApprovalVars {
  approvalId: string;
  decision: "approve" | "reject";
  note: string;
}

const EMPTY_DRAFTS: EntryDraftFields = {
  replyDraft: "",
  feedbackOpen: false,
  feedbackDraft: "",
  approvalNote: "",
  conflictHint: null,
};

function deriveInitialMode(
  routeMode: DecisionsMode | undefined,
  routeSelectedId: string | null,
  totalDecisionsCount: number,
): DecisionsMode {
  if (routeMode) return routeMode;
  if (routeSelectedId?.startsWith("briefing:")) return "updates";
  if (routeSelectedId) return "action";
  return totalDecisionsCount > 0 ? "action" : "updates";
}

function collectWorkActionEntries(workItems: WorkItem[], agents: AgentItem[]): InboxEntry[] {
  const entries: InboxEntry[] = [];
  for (const w of workItems) {
    if (isBoardEscalatedWork(w, agents)) {
      entries.push({
        kind: "approval",
        id: `approval:${w.work_id}`,
        work: w,
        atNs: w.updated_at_ns ?? w.created_at_ns ?? 0,
      });
    }
    for (const el of getBoardOpenElicitations(w)) {
      entries.push({
        kind: "elicitation",
        id: `elicit:${el.entry_id}`,
        work: w,
        entry: el,
        atNs: el.created_at_ns,
      });
    }
  }
  return entries;
}

function buildInboxEntries({
  pendingApprovals,
  workItems,
  agents,
  outbox,
  repoBranches,
  briefings,
}: {
  pendingApprovals: ApprovalItem[];
  workItems: WorkItem[];
  agents: AgentItem[];
  outbox: OutboxItem[];
  repoBranches: RepoBranchItem[];
  briefings: BriefingItem[];
}): { actionEntries: InboxEntry[]; updateEntries: InboxEntry[] } {
  const approvalReqEntries: InboxEntry[] = pendingApprovals.map((req) => ({
    kind: "approval_request",
    id: `approval_req:${req.approval_id}`,
    approval: req,
    atNs: req.created_at_ns,
  }));
  const workEntries = collectWorkActionEntries(workItems, agents);
  const outboxEntries: InboxEntry[] = outbox
    .filter((o) => o.state === "outcome_unknown")
    .map((o) => ({ kind: "outbox", id: `outbox:${o.outbox_id}`, outbox: o, atNs: 0 }));
  const branchEntries: InboxEntry[] = repoBranches
    .filter((b) => b.kind === "consolidation" || b.kind === "conflict")
    .map((b) => ({ kind: "branch", id: `branch:${b.name}`, branch: b, atNs: b.timestamp_ns }));
  const updateEntries: InboxEntry[] = briefings.map((b) => ({
    kind: "briefing",
    id: `briefing:${b.entry_id}`,
    briefing: b,
    atNs: b.created_at_ns,
  }));

  return {
    actionEntries: [...approvalReqEntries, ...workEntries, ...outboxEntries, ...branchEntries],
    updateEntries,
  };
}

function isEditableEventTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return (
    target.tagName === "INPUT" ||
    target.tagName === "TEXTAREA" ||
    target.tagName === "SELECT" ||
    target.isContentEditable
  );
}

function ApprovalsErrorBanner({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  return (
    <div className="sd-pad-banner-top">
      <Notice
        tone="warning"
        title="Could not load pending approval requests"
        action={
          <Button type="button" size="compact" emphasis="quiet" onClick={onRetry}>
            Retry
          </Button>
        }
      >
        {error instanceof Error ? error.message : "Dual-control approvals query failed."}
      </Notice>
    </div>
  );
}

function DecisionsKeyboardLegend({ showApprovalKeys }: { showApprovalKeys: boolean }) {
  return (
    <aside className="sd-kbd-legend" aria-label="Keyboard shortcuts">
      <span className="sd-kbd-legend-item">
        <span className="sd-kbd-key">J</span>
        <span className="sd-kbd-key">K</span>
        Navigate
      </span>
      {showApprovalKeys && (
        <>
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">A</span>
            Approve
          </span>
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">R</span>
            Request changes
          </span>
        </>
      )}
      <span className="sd-kbd-legend-item">
        <span className="sd-kbd-key">⌘K</span>
        Command
      </span>
    </aside>
  );
}

function ApproveWorkConfirmDialog({
  work,
  onClose,
  onConfirm,
}: {
  work: WorkItem;
  onClose: () => void;
  onConfirm: () => Promise<void>;
}) {
  const branch = extractWorkBranch(work);
  return (
    <ConsequenceConfirmDialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={branch ? `Merge & approve "${work.title}"?` : `Approve "${work.title}"?`}
      whatChanges={
        branch
          ? `Atomically merges ${branch} into main, marks work complete, and unblocks dependents.`
          : `Marks "${work.title}" complete and unblocks dependent items.`
      }
      whatStaysUntouched="Unrelated branches, financial books, and active employee cycles remain untouched."
      confirmLabel={branch ? "Merge & Approve" : "Approve"}
      tone="brand"
      onConfirm={onConfirm}
    />
  );
}

function stepSelectionId(
  entries: readonly InboxEntry[],
  activeId: string | null,
  delta: -1 | 1,
): string | null {
  const curIdx = activeId ? entries.findIndex((item) => item.id === activeId) : 0;
  const nextIdx = Math.min(entries.length - 1, Math.max(0, curIdx + delta));
  return entries[nextIdx]?.id ?? null;
}

function resolveActiveEntry(
  entries: readonly InboxEntry[],
  selectedId: string | null,
): InboxEntry | null {
  if (entries.length === 0) return null;
  if (selectedId) {
    const found = entries.find((e) => e.id === selectedId);
    if (found) return found;
  }
  return entries[0] ?? null;
}

function formatApprovalToast(workTitle: string, publishedBranch: string | null): string {
  return publishedBranch
    ? `Merged ${publishedBranch} and approved "${workTitle}".`
    : `Approved "${workTitle}".`;
}

function DecisionDetailPane({
  mode,
  approvalsError,
  onRetryApprovals,
  activeEntry,
  agents,
  workItems,
  shifts,
  activePauses,
  busy,
  pendingApprovalDecision,
  drafts,
  onUpdateDrafts,
  onRequestApprove,
  onRequestChanges,
  onDecideApproval,
  onSubmitReply,
  onReconcileOutbox,
  onResolveOutbox,
  onOpenWorkDetail,
  onOpenDiffReview,
  onOpenEmployeeDesk,
  onOpenRepoFile,
  onOpenDirectCeo,
}: {
  mode: DecisionsMode;
  approvalsError: { isError: boolean; error: unknown };
  onRetryApprovals: () => void;
  activeEntry: InboxEntry | null;
  agents: AgentItem[];
  workItems: WorkItem[];
  shifts: ReturnType<typeof useCompany>["data"]["shifts"];
  activePauses: string[];
  busy: boolean;
  pendingApprovalDecision: "approve" | "reject" | null;
  drafts: EntryDraftFields;
  onUpdateDrafts: (patch: Partial<EntryDraftFields>) => void;
  onRequestApprove: (work: WorkItem) => void;
  onRequestChanges: (work: WorkItem, explicit?: string) => void;
  onDecideApproval: (approval: ApprovalItem, decision: "approve" | "reject", note: string) => void;
  onSubmitReply: (e: FormEvent, workId: string, replyToEntryId: number, successMsg: string) => void;
  onReconcileOutbox: (o: OutboxItem) => void;
  onResolveOutbox: (o: OutboxItem, outcome: "succeeded" | "failed") => void;
  onOpenWorkDetail: (workId: string) => void;
  onOpenDiffReview: (workId: string) => void;
  onOpenEmployeeDesk: (agentId: string) => void;
  onOpenRepoFile: ReturnType<typeof useCompany>["openRepoFile"];
  onOpenDirectCeo: ReturnType<typeof useCompany>["openDirectCeo"];
}) {
  return (
    <section className="sd-split-detail-col" aria-label="Selected briefing or decision">
      {approvalsError.isError && mode === "action" && (
        <ApprovalsErrorBanner error={approvalsError.error} onRetry={onRetryApprovals} />
      )}
      {!activeEntry ? (
        <div className="sd-split-detail-scroll">
          <EmptyResult
            empty={
              mode === "action"
                ? "No Board sign-offs, approval requests, open elicitations, outbox holds, or conflict branches waiting. Switch to Updates to read recent briefings."
                : "Select an update on the left to read and reply."
            }
          />
        </div>
      ) : activeEntry.kind === "briefing" ? (
        <BriefingDossier
          briefing={activeEntry.briefing}
          agents={agents}
          workItems={workItems}
          shifts={shifts}
          activePauses={activePauses}
          busy={busy}
          replyDraft={drafts.replyDraft}
          onReplyDraftChange={(replyDraft) => onUpdateDrafts({ replyDraft })}
          onSubmitReply={onSubmitReply}
          onOpenWorkDetail={onOpenWorkDetail}
          onOpenRepoFile={onOpenRepoFile}
        />
      ) : (
        <DecisionDossier
          entry={activeEntry}
          agents={agents}
          workItems={workItems}
          shifts={shifts}
          activePauses={activePauses}
          busy={busy}
          pendingApprovalDecision={pendingApprovalDecision}
          conflictHint={drafts.conflictHint}
          feedbackOpen={drafts.feedbackOpen}
          feedbackDraft={drafts.feedbackDraft}
          replyDraft={drafts.replyDraft}
          approvalNote={drafts.approvalNote}
          onFeedbackOpenChange={(feedbackOpen) => onUpdateDrafts({ feedbackOpen })}
          onFeedbackDraftChange={(feedbackDraft) => onUpdateDrafts({ feedbackDraft })}
          onReplyDraftChange={(replyDraft) => onUpdateDrafts({ replyDraft })}
          onApprovalNoteChange={(approvalNote) => onUpdateDrafts({ approvalNote })}
          onRequestApprove={onRequestApprove}
          onRequestChanges={onRequestChanges}
          onDecideApproval={onDecideApproval}
          onRefreshApprovals={onRetryApprovals}
          onSubmitReply={onSubmitReply}
          onReconcileOutbox={onReconcileOutbox}
          onResolveOutbox={onResolveOutbox}
          onOpenWorkDetail={onOpenWorkDetail}
          onOpenDiffReview={onOpenDiffReview}
          onOpenEmployeeDesk={onOpenEmployeeDesk}
          onOpenRepoFile={onOpenRepoFile}
          onOpenDirectCeo={onOpenDirectCeo}
        />
      )}

      <DecisionsKeyboardLegend showApprovalKeys={activeEntry?.kind === "approval"} />
    </section>
  );
}

function useDecideApprovalMutation({
  client,
  onClearNote,
  refreshAll,
  pushToast,
}: {
  client: ReturnType<typeof useCompany>["client"];
  onClearNote: () => void;
  refreshAll: () => Promise<void>;
  pushToast: (msg: string) => void;
}) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ approvalId, decision, note }: DecideApprovalVars) => {
      if (!client) return Promise.reject(new Error("Client is not connected."));
      return client.decideApproval(approvalId, decision, note);
    },
    onSuccess: async (res, vars) => {
      onClearNote();
      if (res.execution_error) {
        pushToast(
          `Approved "${res.approval.action}" (${vars.approvalId}), but execution failed: ${res.execution_error}`,
        );
      } else {
        pushToast(
          vars.decision === "approve"
            ? `Approved "${res.approval.action}" (${res.approval.approval_id}).`
            : `Rejected "${res.approval.action}" (${res.approval.approval_id}).`,
        );
      }
      await queryClient.invalidateQueries({ queryKey: APPROVALS_QUERY_ROOT });
      await refreshAll();
    },
    onError: (err) => {
      pushToast(err instanceof Error ? err.message : "Could not record approval decision.");
      if (err instanceof AdminApiError && (err.status === 409 || err.status === 404)) {
        void queryClient.invalidateQueries({ queryKey: APPROVALS_QUERY_ROOT });
      }
    },
  });
}

function useDecisionActions({
  client,
  agents,
  connectors,
  activeDrafts,
  updateDrafts,
  refreshAll,
  pushToast,
  setBusy,
}: {
  client: ReturnType<typeof useCompany>["client"];
  agents: AgentItem[];
  connectors: ReturnType<typeof useCompany>["data"]["connectors"];
  activeDrafts: EntryDraftFields;
  updateDrafts: (patch: Partial<EntryDraftFields>) => void;
  refreshAll: () => Promise<void>;
  pushToast: (msg: string) => void;
  setBusy: (busy: boolean) => void;
}) {
  const handleApproveError = (work: WorkItem, err: unknown) => {
    if (err instanceof AdminApiError && err.status === 409) {
      const owner = humanActorName(work.assignee_id, agents);
      updateDrafts({
        conflictHint:
          err.hint ?? `Merge conflict detected. Send back to ${owner} to rebase onto main.`,
      });
      return;
    }
    pushToast(err instanceof Error ? err.message : "Could not approve item.");
  };

  const handleApproveConfirmed = async (work: WorkItem) => {
    if (!client) return;
    setBusy(true);
    updateDrafts({ conflictHint: null });
    try {
      const { publishedBranch } = await approveWorkProposal(client, work);
      pushToast(formatApprovalToast(work.title, publishedBranch));
      await refreshAll();
    } catch (err) {
      handleApproveError(work, err);
    } finally {
      setBusy(false);
    }
  };

  const handleRequestChanges = async (work: WorkItem, explicit?: string) => {
    if (!client) return;
    const reason = (explicit ?? activeDrafts.feedbackDraft).trim();
    if (!reason) {
      updateDrafts({ feedbackOpen: true });
      return;
    }
    setBusy(true);
    try {
      await client.callAction("work.update", {
        work_id: work.work_id,
        expected_version: work.version,
        status: "open",
        review_feedback: reason,
      });
      updateDrafts({ feedbackDraft: "", feedbackOpen: false, conflictHint: null });
      pushToast(`Sent revision feedback on "${work.title}".`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not request changes.");
    } finally {
      setBusy(false);
    }
  };

  const handleSubmitReply = async (
    e: FormEvent,
    workId: string,
    replyToEntryId: number,
    successMsg: string,
  ) => {
    e.preventDefault();
    const body = activeDrafts.replyDraft.trim();
    if (!client || !body) return;
    setBusy(true);
    try {
      await client.callAction("work.comment", {
        work_id: workId,
        reply_to_entry_id: replyToEntryId,
        body,
      });
      updateDrafts({ replyDraft: "" });
      pushToast(successMsg);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not send reply.");
    } finally {
      setBusy(false);
    }
  };

  const handleReconcileOutbox = async (o: OutboxItem) => {
    if (!client) return;
    const conn = connectors.find(
      (c) => c.connector_id === o.connector_id || c.name === o.connector_id,
    );
    if (!conn) {
      pushToast(`Connector '${o.connector_id}' is not registered — resolve manually.`);
      return;
    }
    setBusy(true);
    try {
      const res = await client.reconcileConnector(conn.name, o.idempotency_key);
      pushToast(`Reconciled ${conn.name}: ${res.outcome.replace(/_/g, " ")}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Reconciliation failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleResolveOutbox = async (o: OutboxItem, outcome: "succeeded" | "failed") => {
    if (!client) return;
    setBusy(true);
    try {
      await client.resolveOutbox(o.outbox_id, outcome, "Resolved from Decisions inbox");
      pushToast(`Marked external action ${outcome}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not resolve action.");
    } finally {
      setBusy(false);
    }
  };

  return {
    handleApproveConfirmed,
    handleRequestChanges,
    handleSubmitReply,
    handleReconcileOutbox,
    handleResolveOutbox,
  };
}

function resolveRouteSyncMode(
  routeMode: DecisionsMode | undefined,
  routeSelectedId: string | null,
): DecisionsMode | null {
  if (routeSelectedId) {
    return routeSelectedId.startsWith("briefing:") ? "updates" : "action";
  }
  return routeMode ?? null;
}

function shouldAutoFocusPendingActions({
  userSwitchedMode,
  routeMode,
  routeSelectedId,
  mode,
  replyDraft,
  pendingApprovalsCount,
}: {
  userSwitchedMode: boolean;
  routeMode: DecisionsMode | undefined;
  routeSelectedId: string | null;
  mode: DecisionsMode;
  replyDraft: string;
  pendingApprovalsCount: number;
}): boolean {
  return (
    !userSwitchedMode &&
    !routeMode &&
    !routeSelectedId &&
    mode === "updates" &&
    !replyDraft.trim() &&
    pendingApprovalsCount > 0
  );
}

function useDecisionInboxState({
  routeMode,
  routeSelectedId,
  pendingApprovals,
  totalDecisionsCount,
  approvalsFetched,
  data,
}: {
  routeMode: DecisionsMode | undefined;
  routeSelectedId: string | null;
  pendingApprovals: ApprovalItem[];
  totalDecisionsCount: number;
  approvalsFetched: boolean;
  data: ReturnType<typeof useCompany>["data"];
}) {
  const routeKey = `${routeMode ?? ""}|${routeSelectedId ?? ""}`;
  const [prevRouteKey, setPrevRouteKey] = useState(routeKey);
  const [userSwitchedMode, setUserSwitchedMode] = useState(false);
  const [initialApprovalsSettled, setInitialApprovalsSettled] = useState(() => approvalsFetched);
  const [mode, setMode] = useState<DecisionsMode>(() =>
    deriveInitialMode(routeMode, routeSelectedId, totalDecisionsCount),
  );
  const [selectedId, setSelectedId] = useState<string | null>(routeSelectedId);
  const [draftState, setDraftState] = useState<EntryDraftState>({
    entryId: null,
    ...EMPTY_DRAFTS,
  });

  if (prevRouteKey !== routeKey) {
    setPrevRouteKey(routeKey);
    if (routeSelectedId) setSelectedId(routeSelectedId);
    const nextMode = resolveRouteSyncMode(routeMode, routeSelectedId);
    if (nextMode) setMode(nextMode);
  }

  const { actionEntries, updateEntries } = useMemo(
    () =>
      buildInboxEntries({
        pendingApprovals,
        workItems: data.workItems,
        agents: data.agents,
        outbox: data.outbox,
        repoBranches: data.repoBranches,
        briefings: data.briefings,
      }),
    [data.agents, data.briefings, data.outbox, data.repoBranches, data.workItems, pendingApprovals],
  );

  const visibleEntries = mode === "action" ? actionEntries : updateEntries;
  const activeEntry = useMemo(
    () => resolveActiveEntry(visibleEntries, selectedId),
    [selectedId, visibleEntries],
  );
  const activeEntryId = activeEntry?.id ?? null;
  const activeDrafts = draftState.entryId === activeEntryId ? draftState : EMPTY_DRAFTS;

  if (!initialApprovalsSettled && approvalsFetched) {
    setInitialApprovalsSettled(true);
    if (
      shouldAutoFocusPendingActions({
        userSwitchedMode,
        routeMode,
        routeSelectedId,
        mode,
        replyDraft: activeDrafts.replyDraft,
        pendingApprovalsCount: pendingApprovals.length,
      })
    ) {
      setMode("action");
    }
  }

  const updateDrafts = (patch: Partial<EntryDraftFields>) => {
    setDraftState((prev) => ({
      ...(prev.entryId === activeEntryId ? prev : EMPTY_DRAFTS),
      entryId: activeEntryId,
      ...patch,
    }));
  };

  const handleModeChange = (next: DecisionsMode) => {
    setUserSwitchedMode(true);
    setMode(next);
  };

  return {
    mode,
    setSelectedId,
    handleModeChange,
    visibleEntries,
    updateEntries,
    activeEntry,
    activeEntryId,
    activeDrafts,
    updateDrafts,
  };
}

function useDecisionKeyboardTriage({
  visibleEntries,
  activeEntry,
  activeEntryId,
  onSelect,
  onOpenDiffReview,
  onRequestApprove,
  onOpenFeedback,
}: {
  visibleEntries: readonly InboxEntry[];
  activeEntry: InboxEntry | null;
  activeEntryId: string | null;
  onSelect: (id: string) => void;
  onOpenDiffReview: (workId: string) => void;
  onRequestApprove: (work: WorkItem) => void;
  onOpenFeedback: () => void;
}) {
  const handleApprovalShortcut = (e: KeyboardEvent, work: WorkItem) => {
    if (e.key === "Enter") {
      e.preventDefault();
      onOpenDiffReview(work.work_id);
    } else if (e.key === "a") {
      e.preventDefault();
      onRequestApprove(work);
    } else if (e.key === "r") {
      e.preventDefault();
      onOpenFeedback();
    }
  };

  // Keyboard triage across visible items; 'a' opens ConsequenceConfirmDialog.
  useWindowEvent(
    "keydown",
    (e: KeyboardEvent) => {
      if (e.defaultPrevented || isEditableEventTarget(e.target)) return;
      if (e.key === "j" || e.key === "k") {
        const nextId = stepSelectionId(visibleEntries, activeEntryId, e.key === "j" ? 1 : -1);
        if (nextId) onSelect(nextId);
        return;
      }
      if (activeEntry?.kind === "approval") {
        handleApprovalShortcut(e, activeEntry.work);
      }
    },
    visibleEntries.length > 0,
  );
}

/**
 * Separated Board Sign-off & Executive Inbox Workspace.
 * Clean 2-mode architecture:
 * - `Action Required`: Approvals, Questions, Outbox Holds, Conflict Branches
 * - `Updates`: Executive Briefings & Outcomes
 */
export function DecisionsWorkspace() {
  const {
    client,
    data,
    activeRoute,
    openDirectCeo,
    openDiffReview,
    openEmployeeDesk,
    openWorkDetail,
    openRepoFile,
    loadMoreBriefings,
    refreshAll,
    pushToast,
  } = useCompany();

  const approvalsQuery = useQuery({
    queryKey: approvalsQueryKey("pending"),
    queryFn: ({ signal }) => {
      if (!client) throw new Error("Client is not connected.");
      return client.listApprovals({ status: "pending" }, { signal });
    },
    enabled: Boolean(client),
  });

  const pendingApprovals = useMemo<ApprovalItem[]>(() => {
    const items = approvalsQuery.data?.items;
    return Array.isArray(items) ? items.filter((item) => item.status === "pending") : [];
  }, [approvalsQuery.data]);

  const totalDecisionsCount = useMemo(
    () =>
      countBoardDecisions({
        workItems: data.workItems,
        agents: data.agents,
        outbox: data.outbox,
        repoBranches: data.repoBranches,
      }) + pendingApprovals.length,
    [data.workItems, data.agents, data.outbox, data.repoBranches, pendingApprovals.length],
  );

  const routeSelectedId =
    activeRoute.kind === "decisions" ? (activeRoute.selectedId ?? null) : null;
  const routeMode = activeRoute.kind === "decisions" ? activeRoute.mode : undefined;

  const [busy, setBusy] = useState(false);
  const [confirmApproveWork, setConfirmApproveWork] = useState<WorkItem | null>(null);

  const inbox = useDecisionInboxState({
    routeMode,
    routeSelectedId,
    pendingApprovals,
    totalDecisionsCount,
    approvalsFetched: approvalsQuery.isFetched,
    data,
  });

  useDecisionKeyboardTriage({
    visibleEntries: inbox.visibleEntries,
    activeEntry: inbox.activeEntry,
    activeEntryId: inbox.activeEntryId,
    onSelect: inbox.setSelectedId,
    onOpenDiffReview: openDiffReview,
    onRequestApprove: setConfirmApproveWork,
    onOpenFeedback: () => inbox.updateDrafts({ feedbackOpen: true }),
  });

  const actions = useDecisionActions({
    client,
    agents: data.agents,
    connectors: data.connectors,
    activeDrafts: inbox.activeDrafts,
    updateDrafts: inbox.updateDrafts,
    refreshAll,
    pushToast,
    setBusy,
  });

  const decideApprovalMutation = useDecideApprovalMutation({
    client,
    onClearNote: () => inbox.updateDrafts({ approvalNote: "" }),
    refreshAll,
    pushToast,
  });

  const handleDecideApproval = (
    approval: ApprovalItem,
    decision: "approve" | "reject",
    note: string,
  ) => {
    if (!client) return;
    decideApprovalMutation.mutate({
      approvalId: approval.approval_id,
      decision,
      note: note.trim(),
    });
  };

  const anyBusy = busy || decideApprovalMutation.isPending;
  const pendingApprovalDecision = decideApprovalMutation.isPending
    ? (decideApprovalMutation.variables?.decision ?? null)
    : null;

  return (
    <section
      className="sd-split-pane"
      aria-label="Exceptions and decisions requiring your attention"
    >
      <DecisionQueue
        mode={inbox.mode}
        onModeChange={inbox.handleModeChange}
        actionCount={totalDecisionsCount}
        updatesCount={inbox.updateEntries.length}
        entries={inbox.visibleEntries}
        activeId={inbox.activeEntryId}
        onSelect={inbox.setSelectedId}
        agents={data.agents}
        hasMoreBriefings={Boolean(data.briefingsNextCursor)}
        onLoadMoreBriefings={() => void loadMoreBriefings()}
      />

      <DecisionDetailPane
        mode={inbox.mode}
        approvalsError={{ isError: approvalsQuery.isError, error: approvalsQuery.error }}
        onRetryApprovals={() => void approvalsQuery.refetch()}
        activeEntry={inbox.activeEntry}
        agents={data.agents}
        workItems={data.workItems}
        shifts={data.shifts}
        activePauses={data.status?.active_pauses ?? []}
        busy={anyBusy}
        pendingApprovalDecision={pendingApprovalDecision}
        drafts={inbox.activeDrafts}
        onUpdateDrafts={inbox.updateDrafts}
        onRequestApprove={setConfirmApproveWork}
        onRequestChanges={(w, exp) => void actions.handleRequestChanges(w, exp)}
        onDecideApproval={handleDecideApproval}
        onSubmitReply={(e, wid, eid, msg) => void actions.handleSubmitReply(e, wid, eid, msg)}
        onReconcileOutbox={(o) => void actions.handleReconcileOutbox(o)}
        onResolveOutbox={(o, res) => void actions.handleResolveOutbox(o, res)}
        onOpenWorkDetail={openWorkDetail}
        onOpenDiffReview={openDiffReview}
        onOpenEmployeeDesk={openEmployeeDesk}
        onOpenRepoFile={openRepoFile}
        onOpenDirectCeo={openDirectCeo}
      />

      {confirmApproveWork && (
        <ApproveWorkConfirmDialog
          work={confirmApproveWork}
          onClose={() => setConfirmApproveWork(null)}
          onConfirm={() => actions.handleApproveConfirmed(confirmApproveWork)}
        />
      )}
    </section>
  );
}
