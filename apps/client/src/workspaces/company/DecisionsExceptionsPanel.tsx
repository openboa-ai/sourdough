import { useMemo, useState, type FormEvent } from "react";
import { Icon, Notice } from "@openboa/yogurt";
import { AdminApiError } from "../../api/client";
import type { InboxItem, WorkEntryItem, WorkItem } from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { approveWorkProposal, useCompany } from "../../state/companyStore";
import {
  cleanBriefingCopy,
  extractWorkBranch,
  extractWorkFiles,
  getBoardOpenElicitations,
  humanActorName,
} from "../../state/format";
import { MarkdownRenderer } from "../../ui/MarkdownRenderer";
import { StatusDot } from "../../ui/StatusDot";

interface DecisionsExceptionsPanelProps {
  pendingApprovals: WorkItem[];
  blockedWork: WorkItem[];
  deadLetterItems: InboxItem[];
  totalDecisions: number;
  totalExceptions: number;
}

export function DecisionsExceptionsPanel({
  pendingApprovals,
  blockedWork,
  deadLetterItems,
  totalDecisions,
  totalExceptions,
}: DecisionsExceptionsPanelProps) {
  const {
    client,
    data,
    openDiffReview,
    openWorkDetail,
    openRepoFile,
    setWorkspace,
    openSystemSection,
    refreshAll,
    pushToast,
  } = useCompany();

  const [elicitDrafts, setElicitDrafts] = useState<Record<string, string>>({});
  const [feedbackDrafts, setFeedbackDrafts] = useState<Record<string, string>>({});
  const [feedbackOpenId, setFeedbackOpenId] = useState<string | null>(null);
  const [conflictByWorkId, setConflictByWorkId] = useState<Record<string, string>>({});
  const [sendingCardId, setSendingCardId] = useState<string | null>(null);
  const [busyDecisionId, setBusyDecisionId] = useState<string | null>(null);
  const [confirmApproveItem, setConfirmApproveItem] = useState<WorkItem | null>(null);

  const boardElicitations = useMemo(
    () =>
      data.workItems.flatMap((w) =>
        getBoardOpenElicitations(w).map((entry) => ({ work: w, entry })),
      ),
    [data.workItems],
  );
  const unknownOutbox = useMemo(
    () => data.outbox.filter((o) => o.state === "outcome_unknown"),
    [data.outbox],
  );
  const escalationBranches = useMemo(
    () => data.repoBranches.filter((b) => b.kind === "consolidation" || b.kind === "conflict"),
    [data.repoBranches],
  );

  if (totalDecisions === 0 && totalExceptions === 0) {
    return null;
  }

  const handleApproveConfirmed = async (item: WorkItem) => {
    if (!client) return;
    setBusyDecisionId(item.work_id);
    setConflictByWorkId((prev) => {
      const next = { ...prev };
      delete next[item.work_id];
      return next;
    });
    try {
      const { publishedBranch } = await approveWorkProposal(client, item);
      pushToast(
        publishedBranch
          ? `Merged ${publishedBranch} and approved "${item.title}".`
          : `Approved "${item.title}".`,
      );
      await refreshAll();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        const owner = humanActorName(item.assignee_id, data.agents);
        setConflictByWorkId((prev) => ({
          ...prev,
          [item.work_id]:
            err.hint ?? `Merge conflict detected. Send back to ${owner} to rebase onto main.`,
        }));
      } else {
        pushToast(err instanceof Error ? err.message : "Could not approve deliverable.");
      }
    } finally {
      setBusyDecisionId(null);
    }
  };

  const handleRequestChanges = async (item: WorkItem, explicitReason?: string) => {
    if (!client) return;
    const reason = (explicitReason ?? feedbackDrafts[item.work_id] ?? "").trim();
    if (!reason) {
      setFeedbackOpenId(item.work_id);
      return;
    }
    setBusyDecisionId(item.work_id);
    try {
      await client.callAction("work.update", {
        work_id: item.work_id,
        expected_version: item.version,
        status: "open",
        review_feedback: reason,
      });
      setFeedbackDrafts((prev) => ({ ...prev, [item.work_id]: "" }));
      setFeedbackOpenId(null);
      setConflictByWorkId((prev) => {
        const next = { ...prev };
        delete next[item.work_id];
        return next;
      });
      pushToast(`Sent revision feedback to ${humanActorName(item.assignee_id, data.agents)}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not request changes.");
    } finally {
      setBusyDecisionId(null);
    }
  };

  const handleAnswerElicitation = async (
    e: FormEvent,
    work: WorkItem,
    entry: WorkEntryItem,
  ) => {
    e.preventDefault();
    const key = String(entry.entry_id);
    const body = (elicitDrafts[key] ?? "").trim();
    if (!client || !body) return;
    setSendingCardId(`elicit-${key}`);
    try {
      await client.callAction("work.comment", {
        work_id: work.work_id,
        reply_to_entry_id: entry.entry_id,
        body,
      });
      setElicitDrafts((prev) => ({ ...prev, [key]: "" }));
      pushToast(`Answered question on "${work.title}" and resumed work.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not submit answer.");
    } finally {
      setSendingCardId(null);
    }
  };

  const totalAttention = totalDecisions + totalExceptions;
  const shownElicitations = boardElicitations.slice(0, 1);
  const shownApprovals = pendingApprovals.slice(0, shownElicitations.length > 0 ? 1 : 2);
  const remainingDecisions =
    totalDecisions - shownElicitations.length - shownApprovals.length;

  return (
    <section aria-label="Exceptions and decisions requiring your attention">
      <div className="sd-section-head">
        <span className="sd-section-title">
          Needs your attention
          <span className="sd-utab-count sd-tabular">{totalAttention}</span>
        </span>
        <div className="sd-section-actions">
          {remainingDecisions > 0 && (
            <span className="sd-muted-small sd-tabular">+{remainingDecisions} more</span>
          )}
          <button
            type="button"
            className="sd-link-btn"
            onClick={() => setWorkspace("briefings")}
          >
            <span>Open inbox</span>
            <Icon name="next" />
          </button>
        </div>
      </div>

      {/* Operational Exception Banner (when blocked work, dead-letters, outbox holds or conflicts exist) */}
      {(blockedWork.length > 0 ||
        deadLetterItems.length > 0 ||
        unknownOutbox.length > 0 ||
        escalationBranches.length > 0) && (
        <div style={{ marginBlockEnd: 12 }}>
          <Notice
            tone="danger"
            title="Operational exceptions require intervention"
            action={
              <button
                type="button"
                className="sd-mini-btn"
                onClick={() =>
                  deadLetterItems.length > 0
                    ? openSystemSection("policies")
                    : unknownOutbox.length > 0
                      ? openSystemSection("apps")
                      : setWorkspace("briefings")
                }
              >
                Inspect exceptions
              </button>
            }
          >
            {[
              blockedWork.length > 0 ? `${blockedWork.length} blocked work` : null,
              deadLetterItems.length > 0 ? `${deadLetterItems.length} failed wake` : null,
              unknownOutbox.length > 0 ? `${unknownOutbox.length} unresolved external action` : null,
              escalationBranches.length > 0
                ? `${escalationBranches.length} conflict branch`
                : null,
            ]
              .filter(Boolean)
              .join(" · ")}
          </Notice>
        </div>
      )}

      {/* Compact 2-Column Decision Strip */}
      {(shownElicitations.length > 0 || shownApprovals.length > 0) && (
        <div className="sd-attention-grid">
          {shownElicitations.map(({ work, entry }) => {
            const key = String(entry.entry_id);
            const author = humanActorName(entry.author_id, data.agents);
            const draft = elicitDrafts[key] ?? "";
            return (
              <article
                key={`elicit-${entry.entry_id}`}
                className="sd-attention-card"
                data-urgent="true"
              >
                <div className="sd-attention-top">
                  <StatusDot tone="warning" label={`Question · ${author}`} />
                  <button
                    type="button"
                    className="sd-link-btn"
                    onClick={() => openWorkDetail(work.work_id)}
                  >
                    Open work
                  </button>
                </div>
                <h3 className="sd-attention-title">{work.title}</h3>
                <div className="sd-attention-body">
                  <MarkdownRenderer content={cleanBriefingCopy(entry.body)} compact />
                </div>
                <form
                  className="sd-attention-reply-row"
                  onSubmit={(e) => void handleAnswerElicitation(e, work, entry)}
                >
                  <input
                    type="text"
                    className="sd-native-input"
                    aria-label={`Answer ${author} on ${work.title}`}
                    placeholder={`Answer ${author} to resume work…`}
                    value={draft}
                    onChange={(e) =>
                      setElicitDrafts((prev) => ({ ...prev, [key]: e.target.value }))
                    }
                  />
                  <button
                    type="submit"
                    className="sd-mini-btn"
                    data-tone="inverse"
                    disabled={!draft.trim() || sendingCardId === `elicit-${key}`}
                  >
                    Answer
                  </button>
                </form>
              </article>
            );
          })}

          {shownApprovals.map((item) => {
            const proposer = humanActorName(item.assignee_id, data.agents);
            const branch = extractWorkBranch(item);
            const files = extractWorkFiles(item);
            const conflictHint = conflictByWorkId[item.work_id];
            const isFeedbackOpen = feedbackOpenId === item.work_id;
            const feedbackDraft = feedbackDrafts[item.work_id] ?? "";

            return (
              <article
                key={item.work_id}
                className="sd-attention-card"
                data-urgent="true"
                data-severity={conflictHint ? "danger" : undefined}
              >
                <div className="sd-attention-top">
                  <div style={{ display: "inline-flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                    <StatusDot tone="warning" label={`Approval · ${proposer}`} pulse />
                    {(item.dependents?.length ?? 0) > 0 && (
                      <span className="sd-runtime-chip">
                        unblocks {item.dependents!.length}
                      </span>
                    )}
                  </div>
                  <button
                    type="button"
                    className="sd-link-btn"
                    onClick={() => openWorkDetail(item.work_id)}
                  >
                    Open work
                  </button>
                </div>

                <h3 className="sd-attention-title">{item.title}</h3>

                {item.description && (
                  <div className="sd-attention-body">
                    <MarkdownRenderer content={item.description} compact />
                  </div>
                )}

                {conflictHint && (
                  <Notice
                    tone="danger"
                    title="Merge conflict on main"
                    action={
                      <button
                        type="button"
                        className="sd-mini-btn"
                        disabled={busyDecisionId === item.work_id}
                        onClick={() =>
                          void handleRequestChanges(
                            item,
                            `Rebase ${branch ?? "branch"} onto latest main and resolve conflicts before resubmitting.`,
                          )
                        }
                      >
                        Send back to {proposer} to rebase
                      </button>
                    }
                  >
                    {conflictHint}
                  </Notice>
                )}

                {isFeedbackOpen && (
                  <div className="sd-attention-reply-row">
                    <input
                      type="text"
                      className="sd-native-input"
                      aria-label={`Revision feedback for ${item.title}`}
                      placeholder={`Explain what ${proposer} should revise…`}
                      value={feedbackDraft}
                      onChange={(e) =>
                        setFeedbackDrafts((prev) => ({
                          ...prev,
                          [item.work_id]: e.target.value,
                        }))
                      }
                    />
                    <button
                      type="button"
                      className="sd-mini-btn"
                      disabled={!feedbackDraft.trim() || busyDecisionId === item.work_id}
                      onClick={() => void handleRequestChanges(item)}
                    >
                      Send
                    </button>
                  </div>
                )}

                <div className="sd-attention-foot">
                  <div className="sd-file-chip-row">
                    {files.slice(0, 2).map((path) => (
                      <button
                        key={path}
                        type="button"
                        className="sd-file-chip"
                        onClick={() => openRepoFile(path)}
                      >
                        <Icon name="folder" />
                        <span>{path}</span>
                      </button>
                    ))}
                  </div>
                  <div className="sd-section-actions">
                    <button
                      type="button"
                      className="sd-link-btn"
                      onClick={() => openDiffReview(item.work_id)}
                    >
                      Review diff
                    </button>
                    <button
                      type="button"
                      className="sd-mini-btn"
                      disabled={busyDecisionId === item.work_id}
                      onClick={() => setFeedbackOpenId(isFeedbackOpen ? null : item.work_id)}
                    >
                      Changes
                    </button>
                    <button
                      type="button"
                      className="sd-mini-btn"
                      data-tone="inverse"
                      disabled={busyDecisionId === item.work_id}
                      onClick={() => setConfirmApproveItem(item)}
                    >
                      {branch ? "Merge & Approve" : "Approve"}
                    </button>
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}

      {confirmApproveItem && (
        <ConsequenceConfirmDialog
          open={Boolean(confirmApproveItem)}
          onOpenChange={(open) => {
            if (!open) setConfirmApproveItem(null);
          }}
          title={
            extractWorkBranch(confirmApproveItem)
              ? `Merge & approve "${confirmApproveItem.title}"?`
              : `Approve "${confirmApproveItem.title}"?`
          }
          whatChanges={
            extractWorkBranch(confirmApproveItem)
              ? `Atomically merges ${extractWorkBranch(confirmApproveItem)} into main, marks work complete, and unblocks downstream items.`
              : `Marks "${confirmApproveItem.title}" complete and unblocks dependent company work.`
          }
          whatStaysUntouched="Unrelated company branches, financial ledger books, and other active employee runs continue uninterrupted."
          confirmLabel={extractWorkBranch(confirmApproveItem) ? "Merge & Approve" : "Approve"}
          tone="brand"
          onConfirm={() => handleApproveConfirmed(confirmApproveItem)}
        />
      )}
    </section>
  );
}
