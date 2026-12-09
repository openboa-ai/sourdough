import { Button, EmptyResult, Notice } from "@openboa/yogurt";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { AdminApiError } from "../../api/client";
import type { ApprovalItem, DecisionsMode, OutboxItem, WorkItem } from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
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

  const queryClient = useQueryClient();

  const approvalsQuery = useQuery({
    queryKey: approvalsQueryKey("pending"),
    queryFn: ({ signal }) => client!.listApprovals({ status: "pending" }, { signal }),
    enabled: Boolean(client),
  });

  const pendingApprovals = useMemo<ApprovalItem[]>(() => {
    const items = approvalsQuery.data?.items;
    if (!Array.isArray(items)) return [];
    return items.filter((item) => item.status === "pending");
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

  const userSwitchedModeRef = useRef(false);
  const initialApprovalsSettledRef = useRef(false);
  const [mode, setMode] = useState<DecisionsMode>(() => {
    if (routeMode) return routeMode;
    if (routeSelectedId?.startsWith("briefing:")) return "updates";
    if (routeSelectedId) return "action";
    return totalDecisionsCount > 0 ? "action" : "updates";
  });
  const [selectedId, setSelectedId] = useState<string | null>(routeSelectedId);
  const [replyDraft, setReplyDraft] = useState("");
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const [feedbackDraft, setFeedbackDraft] = useState("");
  const [approvalNote, setApprovalNote] = useState("");
  const [conflictHint, setConflictHint] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmApproveWork, setConfirmApproveWork] = useState<WorkItem | null>(null);

  const handleModeChange = (next: DecisionsMode) => {
    userSwitchedModeRef.current = true;
    setMode(next);
  };

  useEffect(() => {
    if (routeMode) {
      setMode(routeMode);
    }
    if (!routeSelectedId) return;
    setSelectedId(routeSelectedId);
    setMode(routeSelectedId.startsWith("briefing:") ? "updates" : "action");
  }, [routeMode, routeSelectedId]);

  useEffect(() => {
    if (initialApprovalsSettledRef.current) return;
    if (!approvalsQuery.isFetched) return;
    initialApprovalsSettledRef.current = true;
    if (
      !userSwitchedModeRef.current &&
      !routeMode &&
      !routeSelectedId &&
      mode === "updates" &&
      !replyDraft.trim() &&
      pendingApprovals.length > 0
    ) {
      setMode("action");
    }
  }, [
    approvalsQuery.isFetched,
    mode,
    pendingApprovals.length,
    replyDraft,
    routeMode,
    routeSelectedId,
  ]);

  const { actionEntries, updateEntries } = useMemo(() => {
    const actions: InboxEntry[] = [];
    for (const req of pendingApprovals) {
      actions.push({
        kind: "approval_request",
        id: `approval_req:${req.approval_id}`,
        approval: req,
        atNs: req.created_at_ns,
      });
    }
    for (const w of data.workItems) {
      if (isBoardEscalatedWork(w, data.agents)) {
        actions.push({
          kind: "approval",
          id: `approval:${w.work_id}`,
          work: w,
          atNs: w.updated_at_ns ?? w.created_at_ns ?? 0,
        });
      }
      for (const el of getBoardOpenElicitations(w)) {
        actions.push({
          kind: "elicitation",
          id: `elicit:${el.entry_id}`,
          work: w,
          entry: el,
          atNs: el.created_at_ns,
        });
      }
    }
    for (const o of data.outbox) {
      if (o.state === "outcome_unknown") {
        actions.push({
          kind: "outbox",
          id: `outbox:${o.outbox_id}`,
          outbox: o,
          atNs: 0,
        });
      }
    }
    for (const b of data.repoBranches) {
      if (b.kind === "consolidation" || b.kind === "conflict") {
        actions.push({
          kind: "branch",
          id: `branch:${b.name}`,
          branch: b,
          atNs: b.timestamp_ns,
        });
      }
    }

    const updates: InboxEntry[] = data.briefings.map((b) => ({
      kind: "briefing",
      id: `briefing:${b.entry_id}`,
      briefing: b,
      atNs: b.created_at_ns,
    }));

    return { actionEntries: actions, updateEntries: updates };
  }, [
    data.agents,
    data.briefings,
    data.outbox,
    data.repoBranches,
    data.workItems,
    pendingApprovals,
  ]);

  const visibleEntries = mode === "action" ? actionEntries : updateEntries;

  const activeEntry = useMemo(() => {
    if (visibleEntries.length === 0) return null;
    if (selectedId) {
      const found = visibleEntries.find((e) => e.id === selectedId);
      if (found) return found;
    }
    return visibleEntries[0];
  }, [selectedId, visibleEntries]);

  useEffect(() => {
    setFeedbackOpen(false);
    setFeedbackDraft("");
    setApprovalNote("");
    setConflictHint(null);
    setReplyDraft("");
  }, [activeEntry?.id]);

  // Keyboard triage across visible items; 'a' opens ConsequenceConfirmDialog.
  useEffect(() => {
    if (visibleEntries.length === 0) return;
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable)
      ) {
        return;
      }
      const curIdx = activeEntry
        ? visibleEntries.findIndex((item) => item.id === activeEntry.id)
        : 0;

      if (e.key === "j") {
        const next = visibleEntries[Math.min(visibleEntries.length - 1, curIdx + 1)];
        if (next) setSelectedId(next.id);
      } else if (e.key === "k") {
        const prev = visibleEntries[Math.max(0, curIdx - 1)];
        if (prev) setSelectedId(prev.id);
      } else if (activeEntry?.kind === "approval") {
        if (e.key === "Enter") {
          e.preventDefault();
          openDiffReview(activeEntry.work.work_id);
        } else if (e.key === "a") {
          e.preventDefault();
          setConfirmApproveWork(activeEntry.work);
        } else if (e.key === "r") {
          e.preventDefault();
          setFeedbackOpen(true);
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [activeEntry, openDiffReview, visibleEntries]);

  const handleApproveConfirmed = async (work: WorkItem) => {
    if (!client) return;
    setBusy(true);
    setConflictHint(null);
    try {
      const { publishedBranch } = await approveWorkProposal(client, work);
      pushToast(
        publishedBranch
          ? `Merged ${publishedBranch} and approved "${work.title}".`
          : `Approved "${work.title}".`,
      );
      await refreshAll();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        const owner = humanActorName(work.assignee_id, data.agents);
        setConflictHint(
          err.hint ?? `Merge conflict detected. Send back to ${owner} to rebase onto main.`,
        );
      } else {
        pushToast(err instanceof Error ? err.message : "Could not approve item.");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleRequestChanges = async (work: WorkItem, explicit?: string) => {
    if (!client) return;
    const reason = (explicit ?? feedbackDraft).trim();
    if (!reason) {
      setFeedbackOpen(true);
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
      setFeedbackDraft("");
      setFeedbackOpen(false);
      setConflictHint(null);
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
    const body = replyDraft.trim();
    if (!client || !body) return;
    setBusy(true);
    try {
      await client.callAction("work.comment", {
        work_id: workId,
        reply_to_entry_id: replyToEntryId,
        body,
      });
      setReplyDraft("");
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
    const conn = data.connectors.find(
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

  const decideApprovalMutation = useMutation({
    mutationFn: ({
      approvalId,
      decision,
      note,
    }: {
      approvalId: string;
      decision: "approve" | "reject";
      note: string;
    }) => client!.decideApproval(approvalId, decision, note),
    onSuccess: async (res, vars) => {
      setApprovalNote("");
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

  return (
    <div className="sd-split-pane" aria-label="Exceptions and decisions requiring your attention">
      <DecisionQueue
        mode={mode}
        onModeChange={handleModeChange}
        actionCount={totalDecisionsCount}
        updatesCount={updateEntries.length}
        entries={visibleEntries}
        activeId={activeEntry?.id ?? null}
        onSelect={setSelectedId}
        agents={data.agents}
        hasMoreBriefings={Boolean(data.briefingsNextCursor)}
        onLoadMoreBriefings={() => void loadMoreBriefings()}
      />

      <section className="sd-split-detail-col" aria-label="Selected briefing or decision">
        {approvalsQuery.isError && mode === "action" && (
          <div style={{ padding: "12px 24px 0" }}>
            <Notice
              tone="warning"
              title="Could not load pending approval requests"
              action={
                <Button
                  type="button"
                  size="compact"
                  emphasis="quiet"
                  onClick={() => void approvalsQuery.refetch()}
                >
                  Retry
                </Button>
              }
            >
              {approvalsQuery.error instanceof Error
                ? approvalsQuery.error.message
                : "Dual-control approvals query failed."}
            </Notice>
          </div>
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
            agents={data.agents}
            workItems={data.workItems}
            shifts={data.shifts}
            activePauses={data.status?.active_pauses ?? []}
            busy={anyBusy}
            replyDraft={replyDraft}
            onReplyDraftChange={setReplyDraft}
            onSubmitReply={(e, wid, eid, msg) => void handleSubmitReply(e, wid, eid, msg)}
            onOpenWorkDetail={openWorkDetail}
            onOpenRepoFile={openRepoFile}
          />
        ) : (
          <DecisionDossier
            entry={activeEntry}
            agents={data.agents}
            workItems={data.workItems}
            shifts={data.shifts}
            activePauses={data.status?.active_pauses ?? []}
            busy={anyBusy}
            pendingApprovalDecision={
              decideApprovalMutation.isPending
                ? (decideApprovalMutation.variables?.decision ?? null)
                : null
            }
            conflictHint={conflictHint}
            feedbackOpen={feedbackOpen}
            feedbackDraft={feedbackDraft}
            replyDraft={replyDraft}
            approvalNote={approvalNote}
            onFeedbackOpenChange={setFeedbackOpen}
            onFeedbackDraftChange={setFeedbackDraft}
            onReplyDraftChange={setReplyDraft}
            onApprovalNoteChange={setApprovalNote}
            onRequestApprove={setConfirmApproveWork}
            onRequestChanges={(w, exp) => void handleRequestChanges(w, exp)}
            onDecideApproval={handleDecideApproval}
            onRefreshApprovals={() => void approvalsQuery.refetch()}
            onSubmitReply={(e, wid, eid, msg) => void handleSubmitReply(e, wid, eid, msg)}
            onReconcileOutbox={(o) => void handleReconcileOutbox(o)}
            onResolveOutbox={(o, res) => void handleResolveOutbox(o, res)}
            onOpenWorkDetail={openWorkDetail}
            onOpenDiffReview={openDiffReview}
            onOpenEmployeeDesk={openEmployeeDesk}
            onOpenRepoFile={openRepoFile}
            onOpenDirectCeo={openDirectCeo}
          />
        )}

        <footer className="sd-kbd-legend" aria-label="Keyboard shortcuts">
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">J</span>
            <span className="sd-kbd-key">K</span>
            Navigate
          </span>
          {activeEntry?.kind === "approval" && (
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
        </footer>
      </section>

      {confirmApproveWork && (
        <ConsequenceConfirmDialog
          open={Boolean(confirmApproveWork)}
          onOpenChange={(open) => {
            if (!open) setConfirmApproveWork(null);
          }}
          title={
            extractWorkBranch(confirmApproveWork)
              ? `Merge & approve "${confirmApproveWork.title}"?`
              : `Approve "${confirmApproveWork.title}"?`
          }
          whatChanges={
            extractWorkBranch(confirmApproveWork)
              ? `Atomically merges ${extractWorkBranch(confirmApproveWork)} into main, marks work complete, and unblocks dependents.`
              : `Marks "${confirmApproveWork.title}" complete and unblocks dependent items.`
          }
          whatStaysUntouched="Unrelated branches, financial books, and active employee cycles remain untouched."
          confirmLabel={extractWorkBranch(confirmApproveWork) ? "Merge & Approve" : "Approve"}
          tone="brand"
          onConfirm={() => handleApproveConfirmed(confirmApproveWork)}
        />
      )}
    </div>
  );
}
