import { useEffect, useMemo, useState, type FormEvent } from "react";
import { EmptyResult } from "@openboa/yogurt";
import { AdminApiError } from "../../api/client";
import type { DecisionsMode, OutboxItem, WorkItem } from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { approveWorkProposal, useCompany } from "../../state/companyStore";
import {
  countBoardDecisions,
  extractWorkBranch,
  getBoardOpenElicitations,
  humanActorName,
  isBoardEscalatedWork,
} from "../../state/format";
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

  const totalDecisionsCount = useMemo(
    () =>
      countBoardDecisions({
        workItems: data.workItems,
        agents: data.agents,
        outbox: data.outbox,
        repoBranches: data.repoBranches,
      }),
    [data.workItems, data.agents, data.outbox, data.repoBranches],
  );

  const routeSelectedId =
    activeRoute.kind === "decisions" ? activeRoute.selectedId ?? null : null;
  const routeMode = activeRoute.kind === "decisions" ? activeRoute.mode : undefined;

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
  const [conflictHint, setConflictHint] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmApproveWork, setConfirmApproveWork] = useState<WorkItem | null>(null);

  useEffect(() => {
    if (routeMode) {
      setMode(routeMode);
    }
    if (!routeSelectedId) return;
    setSelectedId(routeSelectedId);
    setMode(routeSelectedId.startsWith("briefing:") ? "updates" : "action");
  }, [routeMode, routeSelectedId]);

  const { actionEntries, updateEntries } = useMemo(() => {
    const actions: InboxEntry[] = [];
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
  }, [data.agents, data.briefings, data.outbox, data.repoBranches, data.workItems]);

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

  return (
    <div
      className="sd-split-pane"
      aria-label="Exceptions and decisions requiring your attention"
    >
      <DecisionQueue
        mode={mode}
        onModeChange={setMode}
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
            busy={busy}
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
            busy={busy}
            conflictHint={conflictHint}
            feedbackOpen={feedbackOpen}
            feedbackDraft={feedbackDraft}
            replyDraft={replyDraft}
            onFeedbackOpenChange={setFeedbackOpen}
            onFeedbackDraftChange={setFeedbackDraft}
            onReplyDraftChange={setReplyDraft}
            onRequestApprove={setConfirmApproveWork}
            onRequestChanges={(w, exp) => void handleRequestChanges(w, exp)}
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
          {mode === "action" && (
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
