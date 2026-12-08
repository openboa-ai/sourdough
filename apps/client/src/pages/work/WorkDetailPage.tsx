import { useEffect, useState, type FormEvent } from "react";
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
  TextField,
  Textarea,
} from "@openboa/yogurt";
import { MarkdownView } from "@openboa/yogurt/agent-kit";
import type { WorkItem } from "../../api/types";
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
import { AgentRelay } from "../../ui/AgentRelay";
import { WorkActivityThread } from "./WorkActivityThread";
import { WorkMetaRail } from "./WorkMetaRail";

const VERDICT_OPTIONS = [
  { id: "exceeded", label: "Exceeded target" },
  { id: "met", label: "Met target" },
  { id: "mixed", label: "Mixed results" },
  { id: "missed", label: "Missed target" },
];

export function deriveVerificationBadge(entry: {
  author_id: string;
  meta?: Record<string, unknown> | null;
}): { tone: "success" | "danger" | "neutral"; label: string } {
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

export function WorkDetailPage({ workId }: { workId: string }) {
  const {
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

  const [details, setDetails] = useState<WorkItem | null>(
    () => data.workItems.find((w) => w.work_id === workId) ?? null,
  );
  const [loading, setLoading] = useState(false);
  const [commentBody, setCommentBody] = useState("");
  const [posting, setPosting] = useState(false);

  const [outcomeOpen, setOutcomeOpen] = useState(false);
  const [verdict, setVerdict] = useState<"exceeded" | "met" | "missed" | "mixed">("met");
  const [summary, setSummary] = useState("");
  const [followUpTitle, setFollowUpTitle] = useState("");
  const [recordingOutcome, setRecordingOutcome] = useState(false);
  const [confirmApproveOpen, setConfirmApproveOpen] = useState(false);

  const loadDetails = async (id: string) => {
    if (!client) return;
    setLoading(true);
    try {
      const res = await client.callAction<WorkItem>("work.get", {
        work_id: id,
        entries_limit: 50,
      });
      setDetails(res);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not load work details.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    setOutcomeOpen(false);
    setCommentBody("");
    void loadDetails(workId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workId]);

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
      await loadDetails(details.work_id);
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
      await loadDetails(details.work_id);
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
    await loadDetails(details.work_id);
    await refreshAll();
  };

  if (loading && !details) {
    return (
      <div className="sd-stage-inner" style={{ padding: 28 }}>
        <EmptyResult empty="Loading work item details…" />
      </div>
    );
  }

  if (!details) {
    return (
      <div className="sd-stage-inner" style={{ padding: 28 }}>
        <EmptyResult empty="Work item not found." />
      </div>
    );
  }

  const st = hasBoardOpenElicitation(details)
    ? { label: "Needs your input", tone: "warning" as const }
    : humanWorkStatus(details.status);
  const health = humanWorkHealth(details.health);
  const outcome = humanOutcomeStatus(details.outcome_status);
  const branch = extractWorkBranch(details);
  const files = extractWorkFiles(details);
  const ownerId = normalizeAgentId(details.assignee_id);
  const isBoardApproval = isBoardEscalatedWork(details, data.agents);
  const canRecordOutcome = details.status === "done" || details.status === "cancelled";

  const children =
    details.children && details.children.length > 0
      ? details.children
      : data.workItems
          .filter((w) => w.parent_id === details.work_id)
          .map((w) => ({
            work_id: w.work_id,
            kind: w.kind ?? ("work" as const),
            title: w.title,
            status: w.status,
            assignee_id: w.assignee_id,
            outcome_status: w.outcome_status ?? ("none" as const),
          }));
  const doneChildren = children.filter((c) => c.status === "done").length;
  const childPct = children.length > 0 ? Math.round((doneChildren / children.length) * 100) : 0;

  const blockedBy = details.blocked_by ?? [];
  const dependents = details.dependents ?? details.blocks ?? [];
  const followsUp = details.follows_up ?? [];
  const entries = details.entries ?? details.open_elicitations ?? [];
  const verificationEntries = entries.filter((e) => e.kind === "verification");
  const hasOpenBoardElicit = hasBoardOpenElicitation(details);

  const lookupTitle = (id: string) =>
    data.workItems.find((w) => w.work_id === id)?.title ?? id;

  return (
    <div className="sd-record-layout">
      <div className="sd-record-main">
        <div className="sd-identity-hero">
          <div style={{ display: "flex", flexDirection: "column", gap: 6, minWidth: 0, flex: 1 }}>
            <div className="sd-section-actions">
              {isBoardApproval || hasOpenBoardElicit ? (
                <Badge tone="warning">{st.label}</Badge>
              ) : (
                <Status tone={st.tone} label={st.label} />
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
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => openDiffReview(details.work_id)}
              >
                Review diff
              </Button>
            )}
            {isBoardApproval && (
              <Button
                type="button"
                emphasis="filled"
                size="compact"
                onClick={() => setConfirmApproveOpen(true)}
              >
                {branch ? "Merge & Approve" : "Approve"}
              </Button>
            )}
          </div>
        </div>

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

        {(details.expected_outcome || details.outcome_summary || canRecordOutcome) && (
          <section className="sd-card-block">
            <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
              <span className="sd-section-title">Expected &amp; observed outcome</span>
              {canRecordOutcome && (
                <Button
                  type="button"
                  emphasis="quiet"
                  size="compact"
                  onClick={() => setOutcomeOpen((v) => !v)}
                >
                  {outcomeOpen ? "Close" : "Record outcome"}
                </Button>
              )}
            </div>
            {details.expected_outcome && (
              <div>
                <span className="sd-coord-cap">Expected</span>
                <p className="sd-md-para" style={{ marginTop: 2 }}>
                  {details.expected_outcome}
                </p>
              </div>
            )}
            {details.outcome_summary && (
              <div>
                <span className="sd-coord-cap">Observed</span>
                <p className="sd-md-para" style={{ marginTop: 2 }}>
                  {details.outcome_summary}
                </p>
              </div>
            )}
            {outcomeOpen && (
              <form
                onSubmit={(e) => void handleRecordOutcome(e)}
                style={{ display: "flex", flexDirection: "column", gap: 8 }}
              >
                <Select
                  label="Observed verdict"
                  hiddenLabel
                  options={VERDICT_OPTIONS}
                  value={verdict}
                  onValueChange={(next) =>
                    setVerdict(next as "exceeded" | "met" | "missed" | "mixed")
                  }
                />
                <Textarea
                  label="Observed business outcome"
                  hiddenLabel
                  rows={3}
                  placeholder="Summarize the actual measured result…"
                  value={summary}
                  onChange={(e) => setSummary(e.target.value)}
                  required
                />
                <TextField
                  label="Optional follow-up title"
                  hiddenLabel
                  placeholder="Optional follow-up work title…"
                  value={followUpTitle}
                  onChange={(e) => setFollowUpTitle(e.target.value)}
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
        )}

        {verificationEntries.length > 0 && (
          <section className="sd-card-block" aria-label="Mission verification entries">
            <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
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
                            : humanActorName(entry.author_id, data.agents)}
                        </span>
                      </div>
                      <span className="sd-label">{entry.body}</span>
                    </div>
                  </div>
                );
              })}
            </div>
          </section>
        )}

        <section className="sd-card-block">
          <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
            <span className="sd-section-title">Sub-items ({children.length})</span>
            <div className="sd-section-actions">
              {children.length > 0 && (
                <div style={{ minInlineSize: 120 }}>
                  <Progress
                    label={`${doneChildren}/${children.length}`}
                    value={childPct}
                    max={100}
                  />
                </div>
              )}
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => openWorkNew(details.work_id)}
              >
                <Icon name="plus" size={14} />
                <span>Add sub-item</span>
              </Button>
            </div>
          </div>

          {children.length === 0 ? (
            <span className="sd-muted-small">No child work items linked under this item.</span>
          ) : (
            <List label="Sub-items">
              {children.map((child) => {
                const fullChild = data.workItems.find((w) => w.work_id === child.work_id);
                const cst =
                  fullChild && isInternalPeerReview(fullChild, data.agents)
                    ? { label: "Peer review", tone: "neutral" as const }
                    : humanWorkStatus(child.status);
                return (
                  <ListRow
                    key={child.work_id}
                    title={child.title}
                    description={humanActorName(child.assignee_id, data.agents)}
                    onActivate={() => openWorkDetail(child.work_id)}
                    trailing={<Status tone={cst.tone} label={cst.label} />}
                  />
                );
              })}
            </List>
          )}
        </section>

        {(blockedBy.length > 0 || dependents.length > 0 || followsUp.length > 0) && (
          <section className="sd-card-block">
            <span className="sd-section-title">Dependencies &amp; lineage</span>
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {blockedBy.length > 0 && (
                <div>
                  <span className="sd-coord-cap">Blocked by</span>
                  <div className="sd-file-chip-row" style={{ marginBlockStart: 4 }}>
                    {blockedBy.map((id) => (
                      <Button
                        key={id}
                        type="button"
                        emphasis="quiet"
                        size="compact"
                        className="sd-file-chip"
                        onClick={() => openWorkDetail(id)}
                      >
                        {lookupTitle(id)}
                      </Button>
                    ))}
                  </div>
                </div>
              )}
              {dependents.length > 0 && (
                <div>
                  <span className="sd-coord-cap">Unblocks on completion</span>
                  <div className="sd-file-chip-row" style={{ marginBlockStart: 4 }}>
                    {dependents.map((id) => (
                      <Button
                        key={id}
                        type="button"
                        emphasis="quiet"
                        size="compact"
                        className="sd-file-chip"
                        onClick={() => openWorkDetail(id)}
                      >
                        {lookupTitle(id)}
                      </Button>
                    ))}
                  </div>
                </div>
              )}
              {followsUp.length > 0 && (
                <div>
                  <span className="sd-coord-cap">Follows up</span>
                  <div className="sd-file-chip-row" style={{ marginBlockStart: 4 }}>
                    {followsUp.map((id) => (
                      <Button
                        key={id}
                        type="button"
                        emphasis="quiet"
                        size="compact"
                        className="sd-file-chip"
                        onClick={() => openWorkDetail(id)}
                      >
                        {lookupTitle(id)}
                      </Button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </section>
        )}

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
        title={branch ? `Merge & approve "${details.title}"?` : `Approve "${details.title}"?`}
        whatChanges={
          branch
            ? `Atomically merges ${branch} into main, marks work complete, and unblocks dependents.`
            : `Marks "${details.title}" complete and unblocks dependent items.`
        }
        whatStaysUntouched="Unrelated branches, financial books, and active employee cycles remain untouched."
        confirmLabel={branch ? "Merge & Approve" : "Approve"}
        tone="brand"
        onConfirm={handleApproveConfirmed}
      />
    </div>
  );
}
