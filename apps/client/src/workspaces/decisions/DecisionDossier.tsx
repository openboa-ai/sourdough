import type { FormEvent } from "react";
import { Icon } from "@openboa/yogurt";
import type { AgentItem, OutboxItem, RepoTabMode, ShiftItem, WorkItem } from "../../api/types";
import {
  cleanBriefingCopy,
  extractWorkBranch,
  extractWorkFiles,
  humanActorName,
  normalizeAgentId,
} from "../../state/format";
import { deriveAvatarStateForAgent, deriveWorkRelaySteps } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { AgentRelay } from "../../ui/AgentRelay";
import { MarkdownRenderer } from "../../ui/MarkdownRenderer";
import { StatusDot } from "../../ui/StatusDot";
import type { InboxEntry } from "./types";

type ActionEntry = Exclude<InboxEntry, { kind: "briefing" }>;

export interface DecisionDossierProps {
  entry: ActionEntry;
  agents: AgentItem[];
  workItems: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
  busy: boolean;
  conflictHint: string | null;
  feedbackOpen: boolean;
  feedbackDraft: string;
  replyDraft: string;
  onFeedbackOpenChange: (open: boolean) => void;
  onFeedbackDraftChange: (v: string) => void;
  onReplyDraftChange: (v: string) => void;
  onRequestApprove: (work: WorkItem) => void;
  onRequestChanges: (work: WorkItem, explicit?: string) => void;
  onSubmitReply: (
    e: FormEvent,
    workId: string,
    replyToEntryId: number,
    successMsg: string,
  ) => void;
  onReconcileOutbox: (o: OutboxItem) => void;
  onResolveOutbox: (o: OutboxItem, outcome: "succeeded" | "failed") => void;
  onOpenWorkDetail: (workId: string) => void;
  onOpenDiffReview: (workId: string) => void;
  onOpenEmployeeDesk: (agentId: string) => void;
  onOpenRepoFile: (path: string, tab?: RepoTabMode) => void;
  onOpenDirectCeo: (opts: { contextLabel?: string; initialText?: string }) => void;
}

/**
 * Flush +Z Editorial Sign-off & Exception Dossier.
 * Zero box-in-box stacking: typography, relay, and telemetry sit directly on +Z;
 * only the single impact comparison well and optional feedback box carve -Z.
 */
export function DecisionDossier({
  entry,
  agents,
  workItems,
  shifts,
  activePauses,
  busy,
  conflictHint,
  feedbackOpen,
  feedbackDraft,
  replyDraft,
  onFeedbackOpenChange,
  onFeedbackDraftChange,
  onReplyDraftChange,
  onRequestApprove,
  onRequestChanges,
  onSubmitReply,
  onReconcileOutbox,
  onResolveOutbox,
  onOpenWorkDetail,
  onOpenDiffReview,
  onOpenEmployeeDesk,
  onOpenRepoFile,
  onOpenDirectCeo,
}: DecisionDossierProps) {
  if (entry.kind === "approval") {
    const work = entry.work;
    const owner = humanActorName(work.assignee_id, agents);
    const ownerId = normalizeAgentId(work.assignee_id);
    const branch = extractWorkBranch(work);
    const files = extractWorkFiles(work);

    return (
      <div className="sd-split-detail-scroll">
        <div className="sd-dossier-stack">
          <header className="sd-dossier-head">
            <div className="sd-dossier-kicker">
              <span className="sd-signoff-tag sd-signoff-tag-detail">
                <span className="sd-signal-pip" aria-hidden="true" />
                <span>
                  Board sign-off · Proposed by {owner} · v{work.version}
                </span>
              </span>
              <button
                type="button"
                className="sd-link-btn"
                onClick={() => onOpenWorkDetail(work.work_id)}
              >
                Open full work
              </button>
            </div>
            <h1 className="sd-dossier-title">{work.title}</h1>
          </header>

          {work.description && <MarkdownRenderer content={work.description} />}

          {/* Flush Agent Relay directly on +Z */}
          <div className="sd-dossier-relay">
            <AgentRelay
              steps={deriveWorkRelaySteps({
                work,
                agents,
                allWork: workItems,
                shifts,
                activePauses,
              })}
              agents={agents}
              size="sm"
              onSelectAgent={(aid) => onOpenEmployeeDesk(aid)}
            />
          </div>

          {/* Flush 4-column telemetry directly on +Z */}
          <div className="sd-dossier-telemetry" aria-label="Proposal verification telemetry">
            <div className="sd-dossier-telemetry-cell">
              <span className="sd-coord-cap">Proposed by</span>
              <div style={{ display: "inline-flex", alignItems: "center", gap: 6, marginTop: 2 }}>
                {ownerId && (
                  <AgentGlyph
                    agentId={ownerId}
                    agents={agents}
                    state={deriveAvatarStateForAgent(
                      work.assignee_id,
                      workItems,
                      shifts,
                      activePauses,
                      agents,
                    )}
                    size={22}
                    showOrbit={false}
                  />
                )}
                <span className="sd-telemetry-val">{owner}</span>
              </div>
            </div>
            <div className="sd-dossier-telemetry-cell">
              <span className="sd-coord-cap">Priority · Rev</span>
              <span className="sd-telemetry-val" style={{ marginTop: 2 }}>
                P{work.priority} · v{work.version}
              </span>
            </div>
            <div className="sd-dossier-telemetry-cell">
              <span className="sd-coord-cap">Deliverables</span>
              <span className="sd-telemetry-val" style={{ marginTop: 2 }}>
                {files.length} file{files.length === 1 ? "" : "s"}
                {branch ? " · staged" : ""}
              </span>
            </div>
            <div className="sd-dossier-telemetry-cell">
              <span className="sd-coord-cap">Blast radius</span>
              <span className="sd-telemetry-val" style={{ marginTop: 2 }}>
                {(work.dependents?.length ?? 0) > 0
                  ? `Unblocks ${work.dependents!.length}`
                  : "Isolated"}
              </span>
            </div>
          </div>

          {/* Single carved -Z impact pocket */}
          <dl className="sd-dossier-impact">
            <dt>What changes</dt>
            <dd>
              {branch
                ? `Atomically merges ${branch} into main before marking complete.`
                : "Marks deliverable approved and unblocks dependent company work."}
            </dd>
            <dt>Stays untouched</dt>
            <dd>
              Charter guardrails, unrelated branches, and financial ledger entries continue as-is.
            </dd>
            {work.expected_outcome && (
              <>
                <dt>Expected outcome</dt>
                <dd>{work.expected_outcome}</dd>
              </>
            )}
          </dl>

          {files.length > 0 && (
            <div className="sd-file-chip-row">
              {files.map((path) => (
                <button
                  key={path}
                  type="button"
                  className="sd-file-chip"
                  onClick={() => onOpenRepoFile(path)}
                >
                  <Icon name="folder" />
                  <span>{path}</span>
                </button>
              ))}
            </div>
          )}

          {conflictHint && (
            <div className="sd-dossier-conflict" role="alert">
              <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
                <span className="sd-dossier-conflict-title">Merge conflict on main</span>
                <span className="sd-muted-small">{conflictHint}</span>
              </div>
              <button
                type="button"
                className="sd-mini-btn"
                disabled={busy}
                onClick={() =>
                  onRequestChanges(
                    work,
                    `Rebase ${branch ?? "branch"} onto latest main before resubmitting.`,
                  )
                }
              >
                Send back to {owner} to rebase
              </button>
            </div>
          )}

          {feedbackOpen && (
            <div className="sd-dossier-reply-box">
              <label className="sd-label" htmlFor="briefing-feedback-input">
                Revision feedback
              </label>
              <textarea
                id="briefing-feedback-input"
                className="sd-native-textarea"
                rows={3}
                placeholder="Describe what needs to change before approval…"
                value={feedbackDraft}
                onChange={(e) => onFeedbackDraftChange(e.target.value)}
              />
              <div className="sd-section-actions">
                <button
                  type="button"
                  className="sd-mini-btn"
                  onClick={() => onFeedbackOpenChange(false)}
                >
                  Cancel
                </button>
                <button
                  type="button"
                  className="sd-mini-btn"
                  data-tone="inverse"
                  disabled={busy || !feedbackDraft.trim()}
                  onClick={() => onRequestChanges(work)}
                >
                  Send feedback
                </button>
              </div>
            </div>
          )}

          <div className="sd-dossier-actions">
            <div className="sd-section-actions">
              {branch && (
                <button
                  type="button"
                  className="sd-mini-btn"
                  onClick={() => onOpenDiffReview(work.work_id)}
                >
                  Review full diff
                </button>
              )}
              <button
                type="button"
                className="sd-link-btn"
                onClick={() =>
                  onOpenDirectCeo({
                    contextLabel: work.title,
                    initialText: `Regarding "${work.title}": `,
                  })
                }
              >
                Discuss with CEO
              </button>
            </div>
            <div className="sd-section-actions">
              <button
                type="button"
                className="sd-mini-btn"
                disabled={busy}
                onClick={() => onFeedbackOpenChange(!feedbackOpen)}
              >
                Request changes (r)
              </button>
              <button
                type="button"
                className="sd-mini-btn"
                data-tone="inverse"
                disabled={busy}
                onClick={() => onRequestApprove(work)}
              >
                {branch ? "Merge & Approve (a)" : "Approve (a)"}
              </button>
            </div>
          </div>
        </div>
      </div>
    );
  }

  if (entry.kind === "elicitation") {
    const author = humanActorName(entry.entry.author_id, agents);
    const authorId = normalizeAgentId(entry.entry.author_id);
    return (
      <>
        <div className="sd-split-detail-scroll">
          <div className="sd-dossier-stack">
            <header className="sd-dossier-head">
              <div className="sd-dossier-kicker">
                <span className="sd-signoff-tag sd-signoff-tag-detail">
                  <span className="sd-signal-pip" aria-hidden="true" />
                  <span>Question awaiting input · Asked by {author}</span>
                </span>
                <button
                  type="button"
                  className="sd-link-btn"
                  onClick={() => onOpenWorkDetail(entry.work.work_id)}
                >
                  Open full work
                </button>
              </div>
              <h1 className="sd-dossier-title">{entry.work.title}</h1>
            </header>

            <MarkdownRenderer content={cleanBriefingCopy(entry.entry.body)} />

            <div className="sd-dossier-telemetry" data-cols="3" aria-label="Question context telemetry">
              <div className="sd-dossier-telemetry-cell">
                <span className="sd-coord-cap">Asked by</span>
                <div style={{ display: "inline-flex", alignItems: "center", gap: 6, marginTop: 2 }}>
                  {authorId && (
                    <AgentGlyph
                      agentId={authorId}
                      agents={agents}
                      size={22}
                      state="waiting"
                      showOrbit={false}
                    />
                  )}
                  <span className="sd-telemetry-val">{author}</span>
                </div>
              </div>
              <div className="sd-dossier-telemetry-cell">
                <span className="sd-coord-cap">Work state</span>
                <span className="sd-telemetry-val" style={{ marginTop: 2 }}>
                  Paused · awaiting reply
                </span>
              </div>
              <div className="sd-dossier-telemetry-cell">
                <span className="sd-coord-cap">Priority</span>
                <span className="sd-telemetry-val" style={{ marginTop: 2 }}>
                  P{entry.work.priority}
                </span>
              </div>
            </div>
          </div>
        </div>

        <form
          className="sd-detail-composer"
          onSubmit={(e) =>
            onSubmitReply(
              e,
              entry.work.work_id,
              entry.entry.entry_id,
              `Answered question on "${entry.work.title}" and resumed work.`,
            )
          }
        >
          <div className="sd-attention-reply-row">
            <input
              type="text"
              className="sd-native-input"
              aria-label="Answer question to resume work"
              placeholder={`Answer ${author} to resume work…`}
              value={replyDraft}
              onChange={(e) => onReplyDraftChange(e.target.value)}
            />
            <button
              type="submit"
              className="sd-mini-btn"
              data-tone="inverse"
              disabled={busy || !replyDraft.trim()}
            >
              Answer &amp; resume
            </button>
          </div>
        </form>
      </>
    );
  }

  if (entry.kind === "outbox") {
    return (
      <div className="sd-split-detail-scroll">
        <div className="sd-dossier-stack">
          <header className="sd-dossier-head">
            <StatusDot tone="danger" label="External action hold · outcome unknown" />
            <h1 className="sd-dossier-title">{entry.outbox.action_name}</h1>
          </header>
          <p className="sd-muted-small">
            Idempotency key: <span className="sd-mono">{entry.outbox.idempotency_key}</span>
          </p>
          <div className="sd-section-actions">
            <button
              type="button"
              className="sd-mini-btn"
              data-tone="inverse"
              disabled={busy}
              onClick={() => onReconcileOutbox(entry.outbox)}
            >
              Reconcile with connector
            </button>
            <button
              type="button"
              className="sd-mini-btn"
              disabled={busy}
              onClick={() => onResolveOutbox(entry.outbox, "succeeded")}
            >
              Mark succeeded
            </button>
            <button
              type="button"
              className="sd-mini-btn"
              data-tone="danger"
              disabled={busy}
              onClick={() => onResolveOutbox(entry.outbox, "failed")}
            >
              Mark failed
            </button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="sd-split-detail-scroll">
      <div className="sd-dossier-stack">
        <header className="sd-dossier-head">
          <StatusDot tone="danger" label={`Escalation branch · ${entry.branch.kind}`} />
          <h1 className="sd-dossier-title sd-mono">{entry.branch.name}</h1>
        </header>
        <p className="sd-md-para">{entry.branch.subject}</p>
        <div className="sd-section-actions">
          <button
            type="button"
            className="sd-mini-btn"
            data-tone="inverse"
            onClick={() => onOpenRepoFile("CHARTER.md", "branches")}
          >
            Inspect branch in Repository
          </button>
        </div>
      </div>
    </div>
  );
}
