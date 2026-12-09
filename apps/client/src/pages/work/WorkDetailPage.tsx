import {
  Badge,
  Button,
  EmptyResult,
  Icon,
  List,
  ListRow,
  Progress,
  Select,
  Status,
  Textarea,
  TextField,
} from "@openboa/yogurt";
import { MarkdownView } from "@openboa/yogurt/agent-kit";
import { useQuery } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import type { AgentItem, JsonObject, WorkEntryItem, WorkItem } from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { approveWorkProposal, useCompany } from "../../state/companyStore";
import {
  extractWorkBranch,
  extractWorkFiles,
  hasBoardOpenElicitation,
  humanActorName,
  humanOutcomeStatus,
  humanWorkHealth,
  humanWorkStatus,
  isBoardEscalatedWork,
  isInternalPeerReview,
  normalizeAgentId,
} from "../../state/format";
import { deriveWorkRelaySteps } from "../../state/graph";
import { WORK_DETAIL_QUERY_ROOT } from "../../state/queryKeys";
import { AgentRelay } from "../../ui/AgentRelay";
import { WorkActivityThread } from "./WorkActivityThread";
import styles from "./WorkDetail.module.css";
import { WorkMetaRail } from "./WorkMetaRail";

type OutcomeVerdict = "exceeded" | "met" | "missed" | "mixed";

const VERDICT_OPTIONS = [
  { id: "exceeded", label: "Exceeded target" },
  { id: "met", label: "Met target" },
  { id: "mixed", label: "Mixed results" },
  { id: "missed", label: "Missed target" },
];

function isOutcomeVerdict(value: string): value is OutcomeVerdict {
  return value === "exceeded" || value === "met" || value === "missed" || value === "mixed";
}

export function deriveVerificationBadge(entry: { author_id: string; meta?: JsonObject | null }): {
  tone: "success" | "danger" | "neutral";
  label: string;
} {
  const isSystem = entry.author_id === "system";
  const passed = entry.meta?.passed;
  if (isSystem) {
    if (passed === true) {
      return { tone: "success", label: "Plane 1 verified" };
    }
    if (passed === false) {
      return { tone: "danger", label: "Verification failed" };
    }
    return { tone: "neutral", label: "Plane 1 receipt" };
  }
  if (passed === false) {
    return { tone: "danger", label: "Reported failed" };
  }
  return { tone: "neutral", label: "Employee reported" };
}

function resolveChildWorkItems(details: WorkItem, allWork: readonly WorkItem[]) {
  if (details.children && details.children.length > 0) {
    return details.children;
  }
  return allWork
    .filter((w) => w.parent_id === details.work_id)
    .map((w) => ({
      work_id: w.work_id,
      kind: w.kind ?? ("work" as const),
      title: w.title,
      status: w.status,
      assignee_id: w.assignee_id,
      outcome_status: w.outcome_status ?? ("none" as const),
    }));
}

function WorkOutcomeSection({
  details,
  canRecordOutcome,
  outcomeOpen,
  verdict,
  summary,
  followUpTitle,
  recordingOutcome,
  onToggleOpen,
  onVerdictChange,
  onSummaryChange,
  onFollowUpTitleChange,
  onSubmit,
}: {
  details: WorkItem;
  canRecordOutcome: boolean;
  outcomeOpen: boolean;
  verdict: OutcomeVerdict;
  summary: string;
  followUpTitle: string;
  recordingOutcome: boolean;
  onToggleOpen: () => void;
  onVerdictChange: (next: OutcomeVerdict) => void;
  onSummaryChange: (next: string) => void;
  onFollowUpTitleChange: (next: string) => void;
  onSubmit: (e: FormEvent) => void;
}) {
  if (!details.expected_outcome && !details.outcome_summary && !canRecordOutcome) {
    return null;
  }
  return (
    <section className="sd-card-block">
      <div className="sd-section-head sd-mb-0">
        <span className="sd-section-title">Expected &amp; observed outcome</span>
        {canRecordOutcome && (
          <Button type="button" emphasis="quiet" size="compact" onClick={onToggleOpen}>
            {outcomeOpen ? "Close" : "Record outcome"}
          </Button>
        )}
      </div>
      {details.expected_outcome && (
        <div>
          <span className="sd-coord-cap">Expected</span>
          <p className="sd-md-para sd-mt-2">{details.expected_outcome}</p>
        </div>
      )}
      {details.outcome_summary && (
        <div>
          <span className="sd-coord-cap">Observed</span>
          <p className="sd-md-para sd-mt-2">{details.outcome_summary}</p>
        </div>
      )}
      {outcomeOpen && (
        <form onSubmit={onSubmit} className="sd-stack-8">
          <Select
            label="Observed verdict"
            hiddenLabel
            options={VERDICT_OPTIONS}
            value={verdict}
            onValueChange={(next) => {
              if (isOutcomeVerdict(next)) onVerdictChange(next);
            }}
          />
          <Textarea
            label="Observed business outcome"
            hiddenLabel
            rows={3}
            placeholder="Summarize the actual measured result…"
            value={summary}
            onChange={(e) => onSummaryChange(e.target.value)}
            required
          />
          <TextField
            label="Optional follow-up title"
            hiddenLabel
            placeholder="Optional follow-up work title…"
            value={followUpTitle}
            onChange={(e) => onFollowUpTitleChange(e.target.value)}
          />
          <div className="sd-section-actions">
            <Button
              type="submit"
              emphasis="filled"
              size="compact"
              disabled={recordingOutcome || !summary.trim()}
            >
              Save outcome
            </Button>
          </div>
        </form>
      )}
    </section>
  );
}

function WorkVerificationSection({
  verificationEntries,
  agents,
}: {
  verificationEntries: readonly WorkEntryItem[];
  agents: readonly AgentItem[];
}) {
  if (verificationEntries.length === 0) return null;
  return (
    <section className="sd-card-block" aria-label="Mission verification entries">
      <div className="sd-section-head sd-mb-0">
        <span className="sd-section-title">
          Validation &amp; verification receipts ({verificationEntries.length})
        </span>
      </div>
      <div className="sd-signal-list">
        {verificationEntries.map((entry) => {
          const badge = deriveVerificationBadge(entry);
          return (
            <div key={entry.entry_id} className="sd-policy-rule-row sd-signal-row">
              <div className="sd-signal-row-copy">
                <div className="sd-section-actions">
                  <Status tone={badge.tone} label={badge.label} />
                  <span className="sd-muted-small">
                    {entry.author_id === "system"
                      ? "Control Plane"
                      : humanActorName(entry.author_id, agents)}
                  </span>
                </div>
                <span className="sd-label">{entry.body}</span>
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}

function WorkSubItemsSection({
  workId,
  childrenItems,
  allWork,
  agents,
  onOpenWorkNew,
  onOpenWorkDetail,
}: {
  workId: string;
  childrenItems: ReturnType<typeof resolveChildWorkItems>;
  allWork: readonly WorkItem[];
  agents: readonly AgentItem[];
  onOpenWorkNew: (parentId: string) => void;
  onOpenWorkDetail: (workId: string) => void;
}) {
  const doneChildren = childrenItems.filter((c) => c.status === "done").length;
  const childPct =
    childrenItems.length > 0 ? Math.round((doneChildren / childrenItems.length) * 100) : 0;

  return (
    <section className="sd-card-block">
      <div className="sd-section-head sd-mb-0">
        <span className="sd-section-title">Sub-items ({childrenItems.length})</span>
        <div className="sd-section-actions">
          {childrenItems.length > 0 && (
            <div className={styles.subItemProgress}>
              <Progress
                label={`${doneChildren}/${childrenItems.length}`}
                value={childPct}
                max={100}
              />
            </div>
          )}
          <Button
            type="button"
            emphasis="quiet"
            size="compact"
            onClick={() => onOpenWorkNew(workId)}
          >
            <Icon name="plus" size={14} />
            <span>Add sub-item</span>
          </Button>
        </div>
      </div>

      {childrenItems.length === 0 ? (
        <span className="sd-muted-small">No child work items linked under this item.</span>
      ) : (
        <List label="Sub-items">
          {childrenItems.map((child) => {
            const fullChild = allWork.find((w) => w.work_id === child.work_id);
            const cst =
              fullChild && isInternalPeerReview(fullChild, agents)
                ? { label: "Peer review", tone: "neutral" as const }
                : humanWorkStatus(child.status);
            return (
              <ListRow
                key={child.work_id}
                title={child.title}
                description={humanActorName(child.assignee_id, agents)}
                onActivate={() => onOpenWorkDetail(child.work_id)}
                trailing={<Status tone={cst.tone} label={cst.label} />}
              />
            );
          })}
        </List>
      )}
    </section>
  );
}

function DependencyChipGroup({
  heading,
  ids,
  lookupTitle,
  onOpenWorkDetail,
}: {
  heading: string;
  ids: readonly string[];
  lookupTitle: (id: string) => string;
  onOpenWorkDetail: (workId: string) => void;
}) {
  if (ids.length === 0) return null;
  return (
    <div>
      <span className="sd-coord-cap">{heading}</span>
      <div className="sd-file-chip-row sd-mt-4">
        {ids.map((id) => (
          <Button
            key={id}
            type="button"
            emphasis="quiet"
            size="compact"
            className="sd-file-chip"
            onClick={() => onOpenWorkDetail(id)}
          >
            {lookupTitle(id)}
          </Button>
        ))}
      </div>
    </div>
  );
}

function WorkDependenciesSection({
  blockedBy,
  dependents,
  followsUp,
  lookupTitle,
  onOpenWorkDetail,
}: {
  blockedBy: readonly string[];
  dependents: readonly string[];
  followsUp: readonly string[];
  lookupTitle: (id: string) => string;
  onOpenWorkDetail: (workId: string) => void;
}) {
  if (blockedBy.length === 0 && dependents.length === 0 && followsUp.length === 0) {
    return null;
  }
  return (
    <section className="sd-card-block">
      <span className="sd-section-title">Dependencies &amp; lineage</span>
      <div className="sd-stack-8">
        <DependencyChipGroup
          heading="Blocked by"
          ids={blockedBy}
          lookupTitle={lookupTitle}
          onOpenWorkDetail={onOpenWorkDetail}
        />
        <DependencyChipGroup
          heading="Unblocks on completion"
          ids={dependents}
          lookupTitle={lookupTitle}
          onOpenWorkDetail={onOpenWorkDetail}
        />
        <DependencyChipGroup
          heading="Follows up"
          ids={followsUp}
          lookupTitle={lookupTitle}
          onOpenWorkDetail={onOpenWorkDetail}
        />
      </div>
    </section>
  );
}

function WorkHeroHeader({
  details,
  statusLabel,
  statusTone,
  isBoardApproval,
  hasOpenBoardElicit,
  branch,
  onOpenDiffReview,
  onOpenConfirmApprove,
}: {
  details: WorkItem;
  statusLabel: string;
  statusTone: "neutral" | "brand" | "success" | "warning" | "danger";
  isBoardApproval: boolean;
  hasOpenBoardElicit: boolean;
  branch: string | null;
  onOpenDiffReview: () => void;
  onOpenConfirmApprove: () => void;
}) {
  const health = humanWorkHealth(details.health);
  const outcome = humanOutcomeStatus(details.outcome_status);

  return (
    <div className="sd-identity-hero">
      <div className="sd-stack-6 sd-flex-1">
        <div className="sd-section-actions">
          {isBoardApproval || hasOpenBoardElicit ? (
            <Badge tone="warning">{statusLabel}</Badge>
          ) : (
            <Status tone={statusTone} label={statusLabel} />
          )}
          <Badge tone={details.priority === 1 ? "danger" : "neutral"} dot={false}>
            P{details.priority}
          </Badge>
          <span className="sd-muted-small">
            {details.kind === "initiative" ? "Initiative" : "Work"} · v{details.version}
          </span>
          {health && <Status tone={health.tone} label={health.label} />}
          {outcome && <Status tone={outcome.tone} label={outcome.label} />}
        </div>
        <h1 className="sd-dossier-title">{details.title}</h1>
      </div>

      <div className="sd-section-actions">
        {branch && (
          <Button type="button" emphasis="quiet" size="compact" onClick={onOpenDiffReview}>
            Review diff
          </Button>
        )}
        {isBoardApproval && (
          <Button type="button" emphasis="filled" size="compact" onClick={onOpenConfirmApprove}>
            {branch ? "Merge & Approve" : "Approve"}
          </Button>
        )}
      </div>
    </div>
  );
}

function buildApproveDialogCopy(title: string, branch: string | null) {
  if (branch) {
    return {
      title: `Merge & approve "${title}"?`,
      whatChanges: `Atomically merges ${branch} into main, marks work complete, and unblocks dependents.`,
      confirmLabel: "Merge & Approve",
    };
  }
  return {
    title: `Approve "${title}"?`,
    whatChanges: `Marks "${title}" complete and unblocks dependent items.`,
    confirmLabel: "Approve",
  };
}

function WorkDetailContent({ workId }: { workId: string }) {
  const {
    baseUrl,
    client,
    data,
    refreshAll,
    pushToast,
    openWorkDetail,
    openWorkNew,
    openEmployeeDesk,
    openDiffReview,
    openShiftTrace,
    openRepoFile,
  } = useCompany();

  const [commentBody, setCommentBody] = useState("");
  const [posting, setPosting] = useState(false);

  const [outcomeOpen, setOutcomeOpen] = useState(false);
  const [verdict, setVerdict] = useState<OutcomeVerdict>("met");
  const [summary, setSummary] = useState("");
  const [followUpTitle, setFollowUpTitle] = useState("");
  const [recordingOutcome, setRecordingOutcome] = useState(false);
  const [confirmApproveOpen, setConfirmApproveOpen] = useState(false);

  const fallbackFromSnapshot = data.workItems.find((w) => w.work_id === workId) ?? null;
  const instanceId = data.status?.instance_id ?? "";

  const detailQuery = useQuery<WorkItem>({
    queryKey: [...WORK_DETAIL_QUERY_ROOT, baseUrl, instanceId, workId],
    queryFn: ({ signal }) => {
      if (!client) return Promise.reject(new Error("Not connected."));
      return client.callAction<WorkItem>(
        "work.get",
        {
          work_id: workId,
          entries_limit: 50,
        },
        { signal },
      );
    },
    enabled: Boolean(client),
    staleTime: 0,
  });

  const details = detailQuery.data ?? fallbackFromSnapshot;

  const handleComment = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !details || !commentBody.trim()) return;
    setPosting(true);
    try {
      const openBoardEl = (details.open_elicitations ?? []).find((el) => {
        const tgt = String(el.meta?.target_id ?? "");
        return tgt === "board" || tgt.startsWith("board:");
      });
      await client.callAction("work.comment", {
        work_id: details.work_id,
        body: commentBody.trim(),
        ...(openBoardEl ? { reply_to_entry_id: openBoardEl.entry_id } : {}),
      });
      setCommentBody("");
      pushToast(openBoardEl ? "Answered open question and resumed work." : "Posted comment.");
      await detailQuery.refetch();
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not post comment.");
    } finally {
      setPosting(false);
    }
  };

  const handleRecordOutcome = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !details || !summary.trim()) return;
    setRecordingOutcome(true);
    try {
      const followUps = followUpTitle.trim()
        ? [{ title: followUpTitle.trim(), assignee_id: details.assignee_id ?? "ceo" }]
        : [];
      await client.callAction("work.record_outcome", {
        work_id: details.work_id,
        verdict,
        summary: summary.trim(),
        ...(followUps.length > 0 ? { follow_ups: followUps } : {}),
      });
      setSummary("");
      setFollowUpTitle("");
      setOutcomeOpen(false);
      pushToast(`Recorded outcome (${verdict}) for "${details.title}".`);
      await detailQuery.refetch();
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not record outcome.");
    } finally {
      setRecordingOutcome(false);
    }
  };

  const handleApproveConfirmed = async () => {
    if (!client || !details) return;
    const { publishedBranch } = await approveWorkProposal(client, details);
    pushToast(
      publishedBranch
        ? `Merged ${publishedBranch} and approved "${details.title}".`
        : `Approved "${details.title}".`,
    );
    await detailQuery.refetch();
    await refreshAll();
  };

  if (detailQuery.isFetching && !details) {
    return (
      <div className="sd-stage-inner sd-p-28">
        <EmptyResult empty="Loading work item details…" />
      </div>
    );
  }

  if (!details) {
    return (
      <div className="sd-stage-inner sd-p-28">
        <EmptyResult empty="Work item not found." />
      </div>
    );
  }

  const hasOpenBoardElicit = hasBoardOpenElicitation(details);
  const st = hasOpenBoardElicit
    ? { label: "Needs your input", tone: "warning" as const }
    : humanWorkStatus(details.status);
  const branch = extractWorkBranch(details);
  const files = extractWorkFiles(details);
  const ownerId = normalizeAgentId(details.assignee_id);
  const isBoardApproval = isBoardEscalatedWork(details, data.agents);
  const canRecordOutcome = details.status === "done" || details.status === "cancelled";

  const children = resolveChildWorkItems(details, data.workItems);
  const blockedBy = details.blocked_by ?? [];
  const dependents = details.dependents ?? details.blocks ?? [];
  const followsUp = details.follows_up ?? [];
  const entries = details.entries ?? details.open_elicitations ?? [];
  const verificationEntries = entries.filter((e) => e.kind === "verification");

  const lookupTitle = (id: string) => data.workItems.find((w) => w.work_id === id)?.title ?? id;
  const approveDialogCopy = buildApproveDialogCopy(details.title, branch);

  return (
    <div className="sd-record-layout">
      <div className="sd-record-main">
        <WorkHeroHeader
          details={details}
          statusLabel={st.label}
          statusTone={st.tone}
          isBoardApproval={isBoardApproval}
          hasOpenBoardElicit={hasOpenBoardElicit}
          branch={branch}
          onOpenDiffReview={() => openDiffReview(details.work_id)}
          onOpenConfirmApprove={() => setConfirmApproveOpen(true)}
        />

        {/* Flush Agent Relay + Description inside one clean +Z folio */}
        <section className="sd-card-block">
          <AgentRelay
            steps={deriveWorkRelaySteps({
              work: details,
              agents: data.agents,
              allWork: data.workItems,
              shifts: data.shifts,
              activePauses: data.status?.active_pauses ?? [],
            })}
            agents={data.agents}
            size="sm"
            onSelectAgent={(aid) => openEmployeeDesk(aid)}
          />
          {details.description && <MarkdownView content={details.description} />}
        </section>

        <WorkOutcomeSection
          details={details}
          canRecordOutcome={canRecordOutcome}
          outcomeOpen={outcomeOpen}
          verdict={verdict}
          summary={summary}
          followUpTitle={followUpTitle}
          recordingOutcome={recordingOutcome}
          onToggleOpen={() => setOutcomeOpen((v) => !v)}
          onVerdictChange={setVerdict}
          onSummaryChange={setSummary}
          onFollowUpTitleChange={setFollowUpTitle}
          onSubmit={(e) => void handleRecordOutcome(e)}
        />

        <WorkVerificationSection verificationEntries={verificationEntries} agents={data.agents} />

        <WorkSubItemsSection
          workId={details.work_id}
          childrenItems={children}
          allWork={data.workItems}
          agents={data.agents}
          onOpenWorkNew={openWorkNew}
          onOpenWorkDetail={openWorkDetail}
        />

        <WorkDependenciesSection
          blockedBy={blockedBy}
          dependents={dependents}
          followsUp={followsUp}
          lookupTitle={lookupTitle}
          onOpenWorkDetail={openWorkDetail}
        />

        <WorkActivityThread
          entries={entries}
          agents={data.agents}
          hasOpenBoardElicit={hasOpenBoardElicit}
          commentBody={commentBody}
          posting={posting}
          onCommentBodyChange={setCommentBody}
          onSubmitComment={(e) => void handleComment(e)}
        />
      </div>

      <WorkMetaRail
        details={details}
        statusLabel={st.label}
        statusTone={st.tone}
        ownerId={ownerId}
        branch={branch}
        files={files}
        agents={data.agents}
        lookupTitle={lookupTitle}
        onOpenEmployeeDesk={openEmployeeDesk}
        onOpenWorkDetail={openWorkDetail}
        onOpenDiffReview={openDiffReview}
        onOpenRepoFile={openRepoFile}
        onOpenShiftTrace={openShiftTrace}
      />

      <ConsequenceConfirmDialog
        open={confirmApproveOpen}
        onOpenChange={setConfirmApproveOpen}
        title={approveDialogCopy.title}
        whatChanges={approveDialogCopy.whatChanges}
        whatStaysUntouched="Unrelated branches, financial books, and active employee cycles remain untouched."
        confirmLabel={approveDialogCopy.confirmLabel}
        tone="brand"
        onConfirm={handleApproveConfirmed}
      />
    </div>
  );
}

export function WorkDetailPage({ workId }: { workId: string }) {
  return <WorkDetailContent key={workId} workId={workId} />;
}
