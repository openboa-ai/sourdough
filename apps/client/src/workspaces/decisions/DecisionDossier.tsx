import { Badge, Button, Icon, Notice, Status, Textarea, TextField } from "@openboa/yogurt";
import { MarkdownView } from "@openboa/yogurt/agent-kit";
import type { FormEvent } from "react";
import type {
  AgentItem,
  ApprovalItem,
  OutboxItem,
  RepoTabMode,
  ShiftItem,
  WorkItem,
} from "../../api/types";
import {
  cleanBriefingCopy,
  extractWorkBranch,
  extractWorkFiles,
  formatFutureRelativeNs,
  formatRelativeNs,
  humanActorName,
  normalizeAgentId,
} from "../../state/format";
import { deriveAvatarStateForAgent, deriveWorkRelaySteps } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { AgentRelay } from "../../ui/AgentRelay";
import type { InboxEntry } from "./types";

type ActionEntry = Exclude<InboxEntry, { kind: "briefing" }>;
type ApprovalEntry = Extract<ActionEntry, { kind: "approval" }>;
type ApprovalRequestEntry = Extract<ActionEntry, { kind: "approval_request" }>;
type ElicitationEntry = Extract<ActionEntry, { kind: "elicitation" }>;
type OutboxEntry = Extract<ActionEntry, { kind: "outbox" }>;
type BranchEntry = Extract<ActionEntry, { kind: "branch" }>;

export interface DecisionDossierProps {
  entry: ActionEntry;
  agents: AgentItem[];
  workItems: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
  busy: boolean;
  pendingApprovalDecision?: "approve" | "reject" | null;
  conflictHint: string | null;
  feedbackOpen: boolean;
  feedbackDraft: string;
  replyDraft: string;
  approvalNote: string;
  onFeedbackOpenChange: (open: boolean) => void;
  onFeedbackDraftChange: (v: string) => void;
  onReplyDraftChange: (v: string) => void;
  onApprovalNoteChange: (v: string) => void;
  onRequestApprove: (work: WorkItem) => void;
  onRequestChanges: (work: WorkItem, explicit?: string) => void;
  onDecideApproval: (approval: ApprovalItem, decision: "approve" | "reject", note: string) => void;
  onRefreshApprovals?: () => void;
  onSubmitReply: (e: FormEvent, workId: string, replyToEntryId: number, successMsg: string) => void;
  onReconcileOutbox: (o: OutboxItem) => void;
  onResolveOutbox: (o: OutboxItem, outcome: "succeeded" | "failed") => void;
  onOpenWorkDetail: (workId: string) => void;
  onOpenDiffReview: (workId: string) => void;
  onOpenEmployeeDesk: (agentId: string) => void;
  onOpenRepoFile: (path: string, tab?: RepoTabMode) => void;
  onOpenDirectCeo: (opts: { contextLabel?: string; initialText?: string }) => void;
}

function WorkApprovalTelemetry({
  work,
  owner,
  ownerId,
  branch,
  fileCount,
  agents,
  workItems,
  shifts,
  activePauses,
}: {
  work: WorkItem;
  owner: string;
  ownerId: string | null;
  branch: string | null;
  fileCount: number;
  agents: AgentItem[];
  workItems: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
}) {
  const dependentCount = work.dependents?.length ?? 0;

  return (
    <section className="sd-dossier-telemetry" aria-label="Proposal verification telemetry">
      <div className="sd-dossier-telemetry-cell">
        <span className="sd-coord-cap">Proposed by</span>
        <div className="sd-inline-6 sd-mt-2">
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
        <span className="sd-telemetry-val sd-mt-2">
          P{work.priority} · v{work.version}
        </span>
      </div>
      <div className="sd-dossier-telemetry-cell">
        <span className="sd-coord-cap">Deliverables</span>
        <span className="sd-telemetry-val sd-mt-2">
          {fileCount} file{fileCount === 1 ? "" : "s"}
          {branch ? " · staged" : ""}
        </span>
      </div>
      <div className="sd-dossier-telemetry-cell">
        <span className="sd-coord-cap">Blast radius</span>
        <span className="sd-telemetry-val sd-mt-2">
          {dependentCount > 0 ? `Unblocks ${dependentCount}` : "Isolated"}
        </span>
      </div>
    </section>
  );
}

function WorkApprovalDossier({
  entry,
  agents,
  workItems,
  shifts,
  activePauses,
  busy,
  conflictHint,
  feedbackOpen,
  feedbackDraft,
  onFeedbackOpenChange,
  onFeedbackDraftChange,
  onRequestApprove,
  onRequestChanges,
  onOpenWorkDetail,
  onOpenDiffReview,
  onOpenEmployeeDesk,
  onOpenRepoFile,
  onOpenDirectCeo,
}: Omit<DecisionDossierProps, "entry"> & { entry: ApprovalEntry }) {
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
            <Badge tone="warning">
              Board sign-off · Proposed by {owner} · v{work.version}
            </Badge>
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              onClick={() => onOpenWorkDetail(work.work_id)}
            >
              Open full work
            </Button>
          </div>
          <h1 className="sd-dossier-title">{work.title}</h1>
        </header>

        {work.description && <MarkdownView content={work.description} />}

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
        <WorkApprovalTelemetry
          work={work}
          owner={owner}
          ownerId={ownerId}
          branch={branch}
          fileCount={files.length}
          agents={agents}
          workItems={workItems}
          shifts={shifts}
          activePauses={activePauses}
        />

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
              <Button
                key={path}
                type="button"
                emphasis="quiet"
                size="compact"
                className="sd-file-chip"
                onClick={() => onOpenRepoFile(path)}
              >
                <Icon name="file" size={14} />
                <span>{path}</span>
              </Button>
            ))}
          </div>
        )}

        {conflictHint && (
          <Notice
            tone="danger"
            title="Merge conflict on main"
            action={
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                disabled={busy}
                onClick={() =>
                  onRequestChanges(
                    work,
                    `Rebase ${branch ?? "branch"} onto latest main before resubmitting.`,
                  )
                }
              >
                Send back to {owner} to rebase
              </Button>
            }
          >
            {conflictHint}
          </Notice>
        )}

        {feedbackOpen && (
          <div className="sd-dossier-reply-box">
            <Textarea
              id="briefing-feedback-input"
              label="Revision feedback"
              rows={3}
              placeholder="Describe what needs to change before approval…"
              value={feedbackDraft}
              onChange={(e) => onFeedbackDraftChange(e.target.value)}
            />
            <div className="sd-section-actions">
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => onFeedbackOpenChange(false)}
              >
                Cancel
              </Button>
              <Button
                type="button"
                emphasis="filled"
                size="compact"
                disabled={busy || !feedbackDraft.trim()}
                onClick={() => onRequestChanges(work)}
              >
                Send feedback
              </Button>
            </div>
          </div>
        )}

        <div className="sd-dossier-actions">
          <div className="sd-section-actions">
            {branch && (
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => onOpenDiffReview(work.work_id)}
              >
                Review full diff
              </Button>
            )}
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              onClick={() =>
                onOpenDirectCeo({
                  contextLabel: work.title,
                  initialText: `Regarding "${work.title}": `,
                })
              }
            >
              Discuss with CEO
            </Button>
          </div>
          <div className="sd-section-actions">
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              disabled={busy}
              onClick={() => onFeedbackOpenChange(!feedbackOpen)}
            >
              Request changes (r)
            </Button>
            <Button
              type="button"
              emphasis="filled"
              size="compact"
              disabled={busy}
              onClick={() => onRequestApprove(work)}
            >
              {branch ? "Merge & Approve (a)" : "Approve (a)"}
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}

function ApprovalRequestImpact({ req, isExpired }: { req: ApprovalItem; isExpired: boolean }) {
  const hasPreview = Boolean(req.preview && Object.keys(req.preview).length > 0);
  const hasRedactedArgs = Boolean(req.args_redacted && Object.keys(req.args_redacted).length > 0);

  return (
    <dl className="sd-dossier-impact">
      <dt>Approval ID</dt>
      <dd className="sd-mono">{req.approval_id}</dd>
      <dt>Arguments hash</dt>
      <dd className="sd-mono">{req.args_hash}</dd>
      {req.expires_at_ns ? (
        <>
          <dt>Expires</dt>
          <dd className="sd-tabular">
            {isExpired ? "Expired" : (formatFutureRelativeNs(req.expires_at_ns) ?? "—")}
          </dd>
        </>
      ) : null}
      {hasPreview && (
        <>
          <dt>Redacted preview</dt>
          <dd>
            <pre className="sd-approval-preview">{JSON.stringify(req.preview, null, 2)}</pre>
          </dd>
        </>
      )}
      {hasRedactedArgs && (
        <>
          <dt>Redacted args</dt>
          <dd>
            <pre className="sd-approval-preview">{JSON.stringify(req.args_redacted, null, 2)}</pre>
          </dd>
        </>
      )}
      {!hasPreview && !hasRedactedArgs && (
        <>
          <dt>Redacted preview</dt>
          <dd>No redacted preview payload attached.</dd>
        </>
      )}
    </dl>
  );
}

function ApprovalRequestDossier({
  entry,
  agents,
  busy,
  pendingApprovalDecision = null,
  approvalNote,
  onApprovalNoteChange,
  onDecideApproval,
  onRefreshApprovals,
  onOpenWorkDetail,
  onOpenDirectCeo,
}: Omit<DecisionDossierProps, "entry"> & { entry: ApprovalRequestEntry }) {
  const req = entry.approval;
  const linkedWorkId = req.work_id;
  const requester = humanActorName(req.requester_id, agents);
  const requesterId = normalizeAgentId(req.requester_id);
  const isExpired = Boolean(req.expires_at_ns && req.expires_at_ns / 1_000_000 <= Date.now());
  const showRequesterGlyph = Boolean(requesterId && agents.some((a) => a.agent_id === requesterId));

  return (
    <div className="sd-split-detail-scroll">
      <div className="sd-dossier-stack">
        <header className="sd-dossier-head">
          <div className="sd-dossier-kicker">
            <Badge tone="warning" dot={false}>
              Dual-control approval · Requested by {requester}
            </Badge>
            {linkedWorkId && (
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => onOpenWorkDetail(linkedWorkId)}
              >
                Open linked work
              </Button>
            )}
          </div>
          <h1 className="sd-dossier-title sd-mono">{req.action}</h1>
        </header>

        {isExpired && (
          <Notice
            tone="warning"
            title="Approval request expired"
            action={
              onRefreshApprovals ? (
                <Button type="button" size="compact" emphasis="quiet" onClick={onRefreshApprovals}>
                  Refresh queue
                </Button>
              ) : undefined
            }
          >
            This approval request passed its expiration window and can no longer be approved.
          </Notice>
        )}

        <section className="sd-dossier-telemetry" aria-label="Approval request telemetry">
          <div className="sd-dossier-telemetry-cell">
            <span className="sd-coord-cap">Requester</span>
            <div className="sd-inline-6 sd-mt-2">
              {showRequesterGlyph && requesterId && (
                <AgentGlyph
                  agentId={requesterId}
                  agents={agents}
                  state="waiting"
                  size={22}
                  showOrbit={false}
                />
              )}
              <span className="sd-telemetry-val">{requester}</span>
            </div>
          </div>
          <div className="sd-dossier-telemetry-cell">
            <span className="sd-coord-cap">Resource</span>
            <span className="sd-telemetry-val sd-mono sd-mt-2">{req.resource}</span>
          </div>
          <div className="sd-dossier-telemetry-cell">
            <span className="sd-coord-cap">Approver</span>
            <span className="sd-telemetry-val sd-mt-2">{req.required_approver}</span>
          </div>
          <div className="sd-dossier-telemetry-cell">
            <span className="sd-coord-cap">Requested</span>
            <span className="sd-telemetry-val sd-tabular sd-mt-2">
              {formatRelativeNs(req.created_at_ns)}
            </span>
          </div>
        </section>

        <ApprovalRequestImpact req={req} isExpired={isExpired} />

        <div className="sd-dossier-reply-box">
          <Textarea
            id="approval-decision-note"
            label="Decision note (optional)"
            rows={2}
            placeholder="Record rationale for the audit log…"
            value={approvalNote}
            onChange={(e) => onApprovalNoteChange(e.target.value)}
          />
        </div>

        <div className="sd-dossier-actions">
          <div className="sd-section-actions">
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              onClick={() =>
                onOpenDirectCeo({
                  contextLabel: req.action,
                  initialText: `Regarding approval request ${req.approval_id} (${req.action} on ${req.resource}): `,
                })
              }
            >
              Discuss with CEO
            </Button>
          </div>
          <div className="sd-section-actions">
            <Button
              type="button"
              emphasis="quiet"
              tone="danger"
              size="compact"
              pending={pendingApprovalDecision === "reject"}
              pendingLabel="Rejecting"
              disabled={busy}
              onClick={() => onDecideApproval(req, "reject", approvalNote)}
            >
              Reject
            </Button>
            <Button
              type="button"
              emphasis="filled"
              tone="brand"
              size="compact"
              pending={pendingApprovalDecision === "approve"}
              pendingLabel="Approving"
              disabled={busy || isExpired}
              onClick={() => onDecideApproval(req, "approve", approvalNote)}
            >
              Approve
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}

function ElicitationDossier({
  entry,
  agents,
  busy,
  replyDraft,
  onReplyDraftChange,
  onSubmitReply,
  onOpenWorkDetail,
}: {
  entry: ElicitationEntry;
  agents: AgentItem[];
  busy: boolean;
  replyDraft: string;
  onReplyDraftChange: (v: string) => void;
  onSubmitReply: (e: FormEvent, workId: string, replyToEntryId: number, successMsg: string) => void;
  onOpenWorkDetail: (workId: string) => void;
}) {
  const author = humanActorName(entry.entry.author_id, agents);
  const authorId = normalizeAgentId(entry.entry.author_id);

  return (
    <>
      <div className="sd-split-detail-scroll">
        <div className="sd-dossier-stack">
          <header className="sd-dossier-head">
            <div className="sd-dossier-kicker">
              <Badge tone="warning">Question awaiting input · Asked by {author}</Badge>
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => onOpenWorkDetail(entry.work.work_id)}
              >
                Open full work
              </Button>
            </div>
            <h1 className="sd-dossier-title">{entry.work.title}</h1>
          </header>

          <MarkdownView content={cleanBriefingCopy(entry.entry.body)} />

          <section
            className="sd-dossier-telemetry"
            data-cols="3"
            aria-label="Question context telemetry"
          >
            <div className="sd-dossier-telemetry-cell">
              <span className="sd-coord-cap">Asked by</span>
              <div className="sd-inline-6 sd-mt-2">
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
              <span className="sd-telemetry-val sd-mt-2">Paused · awaiting reply</span>
            </div>
            <div className="sd-dossier-telemetry-cell">
              <span className="sd-coord-cap">Priority</span>
              <span className="sd-telemetry-val sd-mt-2">P{entry.work.priority}</span>
            </div>
          </section>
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
          <TextField
            label="Answer question to resume work"
            hiddenLabel
            size="compact"
            placeholder={`Answer ${author} to resume work…`}
            value={replyDraft}
            onChange={(e) => onReplyDraftChange(e.target.value)}
          />
          <Button
            type="submit"
            emphasis="filled"
            size="compact"
            disabled={busy || !replyDraft.trim()}
          >
            Answer &amp; resume
          </Button>
        </div>
      </form>
    </>
  );
}

function OutboxHoldDossier({
  entry,
  busy,
  onReconcileOutbox,
  onResolveOutbox,
}: {
  entry: OutboxEntry;
  busy: boolean;
  onReconcileOutbox: (o: OutboxItem) => void;
  onResolveOutbox: (o: OutboxItem, outcome: "succeeded" | "failed") => void;
}) {
  return (
    <div className="sd-split-detail-scroll">
      <div className="sd-dossier-stack">
        <header className="sd-dossier-head">
          <Status tone="danger" label="External action hold · outcome unknown" />
          <h1 className="sd-dossier-title">{entry.outbox.action_name}</h1>
        </header>
        <p className="sd-muted-small">
          Idempotency key: <span className="sd-mono">{entry.outbox.idempotency_key}</span>
        </p>
        <div className="sd-section-actions">
          <Button
            type="button"
            emphasis="filled"
            size="compact"
            disabled={busy}
            onClick={() => onReconcileOutbox(entry.outbox)}
          >
            Reconcile with connector
          </Button>
          <Button
            type="button"
            emphasis="quiet"
            size="compact"
            disabled={busy}
            onClick={() => onResolveOutbox(entry.outbox, "succeeded")}
          >
            Mark succeeded
          </Button>
          <Button
            type="button"
            emphasis="quiet"
            tone="danger"
            size="compact"
            disabled={busy}
            onClick={() => onResolveOutbox(entry.outbox, "failed")}
          >
            Mark failed
          </Button>
        </div>
      </div>
    </div>
  );
}

function EscalationBranchDossier({
  entry,
  onOpenRepoFile,
}: {
  entry: BranchEntry;
  onOpenRepoFile: (path: string, tab?: RepoTabMode) => void;
}) {
  return (
    <div className="sd-split-detail-scroll">
      <div className="sd-dossier-stack">
        <header className="sd-dossier-head">
          <Status tone="danger" label={`Escalation branch · ${entry.branch.kind}`} />
          <h1 className="sd-dossier-title sd-mono">{entry.branch.name}</h1>
        </header>
        <p className="sd-md-para">{entry.branch.subject}</p>
        <div className="sd-section-actions">
          <Button
            type="button"
            emphasis="filled"
            size="compact"
            onClick={() => onOpenRepoFile("CHARTER.md", "branches")}
          >
            Inspect branch in Repository
          </Button>
        </div>
      </div>
    </div>
  );
}

/**
 * Flush +Z Editorial Sign-off & Exception Dossier.
 * Zero box-in-box stacking: typography, relay, and telemetry sit directly on +Z;
 * only the single impact comparison well and optional feedback box carve -Z.
 */
export function DecisionDossier(props: DecisionDossierProps) {
  switch (props.entry.kind) {
    case "approval":
      return <WorkApprovalDossier {...props} entry={props.entry} />;
    case "approval_request":
      return <ApprovalRequestDossier {...props} entry={props.entry} />;
    case "elicitation":
      return (
        <ElicitationDossier
          entry={props.entry}
          agents={props.agents}
          busy={props.busy}
          replyDraft={props.replyDraft}
          onReplyDraftChange={props.onReplyDraftChange}
          onSubmitReply={props.onSubmitReply}
          onOpenWorkDetail={props.onOpenWorkDetail}
        />
      );
    case "outbox":
      return (
        <OutboxHoldDossier
          entry={props.entry}
          busy={props.busy}
          onReconcileOutbox={props.onReconcileOutbox}
          onResolveOutbox={props.onResolveOutbox}
        />
      );
    case "branch":
      return <EscalationBranchDossier entry={props.entry} onOpenRepoFile={props.onOpenRepoFile} />;
  }
}
