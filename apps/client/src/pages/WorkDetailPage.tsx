import { useEffect, useState, type FormEvent } from "react";
import { AgentAvatar, EmptyResult, Icon } from "@openboa/yogurt";
import type { WorkItem } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { approveWorkProposal, useCompany } from "../state/companyStore";
import {
  avatarPropsForAgent,
  extractWorkBranch,
  extractWorkFiles,
  formatCompactTokens,
  formatMinorAmount,
  formatNsDateTime,
  formatRelativeNs,
  hasBoardOpenElicitation,
  humanActorName,
  humanOutcomeStatus,
  humanWorkHealth,
  humanWorkStatus,
  isBoardEscalatedWork,
  isInternalPeerReview,
  normalizeAgentId,
} from "../state/format";
import { deriveWorkRelaySteps } from "../state/graph";
import { AgentRelay } from "../ui/AgentRelay";
import { MarkdownRenderer } from "../ui/MarkdownRenderer";
import { ShareBar } from "../ui/MiniBar";
import { StatusDot } from "../ui/StatusDot";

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
  const stats = details.execution_stats;

  // Resolve children (prefer server children array, fallback to workItems snapshot)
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
  const hasOpenBoardElicit = hasBoardOpenElicitation(details);

  const lookupTitle = (id: string) =>
    data.workItems.find((w) => w.work_id === id)?.title ?? id;

  return (
    <div className="sd-record-layout">
      {/* Main Left Column (68%) */}
      <div className="sd-record-main">
        <div className="sd-identity-hero">
          <div style={{ display: "flex", flexDirection: "column", gap: 8, minWidth: 0, flex: 1 }}>
            <div className="sd-section-actions">
              <StatusDot tone={st.tone} label={st.label} />
              <span className="sd-prio-tag" data-p={details.priority}>
                P{details.priority}
              </span>
              <span className="sd-muted-small">
                {details.kind === "initiative" ? "Initiative" : "Work"} · v{details.version}
              </span>
              {health && <StatusDot tone={health.tone} label={health.label} />}
              {outcome && <StatusDot tone={outcome.tone} label={outcome.label} />}
            </div>
            <h1 className="sd-md-h1" style={{ margin: 0 }}>
              {details.title}
            </h1>
          </div>

          <div className="sd-section-actions">
            {branch && (
              <button
                type="button"
                className="sd-mini-btn"
                onClick={() => openDiffReview(details.work_id)}
              >
                Review diff
              </button>
            )}
            {isBoardApproval && (
              <button
                type="button"
                className="sd-mini-btn"
                data-tone="brand"
                onClick={() => setConfirmApproveOpen(true)}
              >
                {branch ? "Merge & Approve" : "Approve"}
              </button>
            )}
          </div>
        </div>

        {/* Inline Agent Handoff Lineage */}
        <div className="sd-relay-banner">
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
        </div>

        {/* Description */}
        {details.description && <MarkdownRenderer content={details.description} />}

        {/* Expected vs. Observed Outcome */}
        {(details.expected_outcome || details.outcome_summary || canRecordOutcome) && (
          <section className="sd-card-block">
            <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
              <span className="sd-section-title">Expected &amp; observed outcome</span>
              {canRecordOutcome && (
                <button
                  type="button"
                  className="sd-mini-btn"
                  onClick={() => setOutcomeOpen((v) => !v)}
                >
                  {outcomeOpen ? "Close" : "Record outcome"}
                </button>
              )}
            </div>
            {details.expected_outcome && (
              <div>
                <span className="sd-muted-small">Expected</span>
                <p className="sd-md-para">{details.expected_outcome}</p>
              </div>
            )}
            {details.outcome_summary && (
              <div>
                <span className="sd-muted-small">Observed</span>
                <p className="sd-md-para">{details.outcome_summary}</p>
              </div>
            )}
            {outcomeOpen && (
              <form
                onSubmit={(e) => void handleRecordOutcome(e)}
                style={{ display: "flex", flexDirection: "column", gap: 10 }}
              >
                <select
                  aria-label="Observed verdict"
                  className="sd-native-select"
                  value={verdict}
                  onChange={(e) =>
                    setVerdict(e.target.value as "exceeded" | "met" | "missed" | "mixed")
                  }
                >
                  <option value="exceeded">Exceeded target</option>
                  <option value="met">Met target</option>
                  <option value="mixed">Mixed results</option>
                  <option value="missed">Missed target</option>
                </select>
                <textarea
                  className="sd-native-textarea"
                  aria-label="Observed business outcome"
                  rows={3}
                  placeholder="Summarize the actual measured result…"
                  value={summary}
                  onChange={(e) => setSummary(e.target.value)}
                  required
                />
                <input
                  type="text"
                  className="sd-native-input"
                  aria-label="Optional follow-up title"
                  placeholder="Optional follow-up work title…"
                  value={followUpTitle}
                  onChange={(e) => setFollowUpTitle(e.target.value)}
                />
                <div className="sd-section-actions">
                  <button
                    type="submit"
                    className="sd-mini-btn"
                    data-tone="brand"
                    disabled={recordingOutcome || !summary.trim()}
                  >
                    Save outcome
                  </button>
                </div>
              </form>
            )}
          </section>
        )}

        {/* Sub-items (Children) */}
        <section className="sd-card-block">
          <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
            <span className="sd-section-title">
              Sub-items ({children.length})
            </span>
            <div className="sd-section-actions">
              {children.length > 0 && (
                <ShareBar pct={childPct} tone="brand" label={`${doneChildren}/${children.length}`} />
              )}
              <button
                type="button"
                className="sd-mini-btn"
                onClick={() => openWorkNew(details.work_id)}
              >
                <Icon name="plus" />
                <span>Add sub-item</span>
              </button>
            </div>
          </div>

          {children.length === 0 ? (
            <span className="sd-muted-small">No child work items linked under this item.</span>
          ) : (
            <div className="sd-feed-list">
              {children.map((child) => {
                const fullChild = data.workItems.find((w) => w.work_id === child.work_id);
                const cst =
                  fullChild && isInternalPeerReview(fullChild, data.agents)
                    ? { label: "Peer review", tone: "neutral" as const }
                    : humanWorkStatus(child.status);
                return (
                  <button
                    key={child.work_id}
                    type="button"
                    className="sd-feed-row"
                    onClick={() => openWorkDetail(child.work_id)}
                  >
                    <div className="sd-feed-row-main">
                      <StatusDot tone={cst.tone} />
                      <span className="sd-label">{child.title}</span>
                    </div>
                    <div className="sd-section-actions">
                      <span className="sd-muted-small">
                        {humanActorName(child.assignee_id, data.agents)}
                      </span>
                      <StatusDot tone={cst.tone} label={cst.label} />
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </section>

        {/* Dependencies Graph (blocked_by / dependents / follows_up) */}
        {(blockedBy.length > 0 || dependents.length > 0 || followsUp.length > 0) && (
          <section className="sd-card-block">
            <span className="sd-section-title">Dependencies &amp; lineage</span>
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {blockedBy.length > 0 && (
                <div>
                  <span className="sd-muted-small">Blocked by</span>
                  <div className="sd-file-chip-row" style={{ marginBlockStart: 4 }}>
                    {blockedBy.map((id) => (
                      <button
                        key={id}
                        type="button"
                        className="sd-file-chip"
                        onClick={() => openWorkDetail(id)}
                      >
                        {lookupTitle(id)}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              {dependents.length > 0 && (
                <div>
                  <span className="sd-muted-small">Unblocks on completion</span>
                  <div className="sd-file-chip-row" style={{ marginBlockStart: 4 }}>
                    {dependents.map((id) => (
                      <button
                        key={id}
                        type="button"
                        className="sd-file-chip"
                        onClick={() => openWorkDetail(id)}
                      >
                        {lookupTitle(id)}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              {followsUp.length > 0 && (
                <div>
                  <span className="sd-muted-small">Follows up</span>
                  <div className="sd-file-chip-row" style={{ marginBlockStart: 4 }}>
                    {followsUp.map((id) => (
                      <button
                        key={id}
                        type="button"
                        className="sd-file-chip"
                        onClick={() => openWorkDetail(id)}
                      >
                        {lookupTitle(id)}
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </section>
        )}

        {/* Work Thread & Inline Reply */}
        <section className="sd-card-block">
          <span className="sd-section-title">Work thread ({entries.length})</span>
          {entries.length === 0 ? (
            <span className="sd-muted-small">No comments, status updates, or feedback yet.</span>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
              {entries.map((entry) => {
                const aid = normalizeAgentId(entry.author_id);
                return (
                  <div key={entry.entry_id} className="sd-policy-rule-row" style={{ alignItems: "flex-start" }}>
                    {aid && (
                      <AgentAvatar
                        {...avatarPropsForAgent(aid, data.agents)}
                        size={24}
                        label=""
                      />
                    )}
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div className="sd-attention-top">
                        <span className="sd-label">
                          {humanActorName(entry.author_id, data.agents)}{" "}
                          <span className="sd-muted-small">
                            · {entry.kind.replace(/_/g, " ")}
                          </span>
                        </span>
                        <span className="sd-muted-small sd-tabular">
                          {formatRelativeNs(entry.created_at_ns)}
                        </span>
                      </div>
                      <MarkdownRenderer content={entry.body} compact />
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          <form
            className="sd-attention-reply-row"
            onSubmit={(e) => void handleComment(e)}
          >
            <input
              type="text"
              className="sd-native-input"
              aria-label={hasOpenBoardElicit ? "Answer open question" : "Post work comment"}
              placeholder={
                hasOpenBoardElicit
                  ? "Answer open question to resume work…"
                  : "Post a comment or status note…"
              }
              value={commentBody}
              onChange={(e) => setCommentBody(e.target.value)}
            />
            <button
              type="submit"
              className="sd-mini-btn"
              data-tone="inverse"
              disabled={posting || !commentBody.trim()}
            >
              {hasOpenBoardElicit ? "Answer & resume" : "Post"}
            </button>
          </form>
        </section>
      </div>

      {/* Persistent Right Property Rail (308px, --yg-surface) */}
      <aside className="sd-record-rail" aria-label="Work properties and telemetry">
        <div>
          <span className="sd-section-title">Properties</span>
          <dl className="sd-prop-list" style={{ marginBlockStart: 12 }}>
            <div className="sd-prop-row">
              <dt>Status</dt>
              <dd>
                <StatusDot tone={st.tone} label={st.label} />
              </dd>
            </div>
            <div className="sd-prop-row">
              <dt>Owner</dt>
              <dd>
                {ownerId ? (
                  <button
                    type="button"
                    className="sd-link-btn"
                    onClick={() => openEmployeeDesk(ownerId)}
                  >
                    {humanActorName(details.assignee_id, data.agents)}
                  </button>
                ) : (
                  "Unassigned"
                )}
              </dd>
            </div>
            <div className="sd-prop-row">
              <dt>Reviewer</dt>
              <dd>{humanActorName(details.reviewer_id, data.agents)}</dd>
            </div>
            {details.parent_id && (
              <div className="sd-prop-row">
                <dt>Parent</dt>
                <dd>
                  <button
                    type="button"
                    className="sd-link-btn"
                    onClick={() => openWorkDetail(details.parent_id!)}
                  >
                    {details.parent_title ?? lookupTitle(details.parent_id)}
                  </button>
                </dd>
              </div>
            )}
            {details.created_at_ns && (
              <div className="sd-prop-row">
                <dt>Created</dt>
                <dd className="sd-tabular">{formatNsDateTime(details.created_at_ns)}</dd>
              </div>
            )}
          </dl>
        </div>

        {(branch || files.length > 0) && (
          <div>
            <span className="sd-section-title">Deliverables</span>
            <div className="sd-file-chip-row" style={{ marginBlockStart: 10 }}>
              {branch && (
                <button
                  type="button"
                  className="sd-file-chip"
                  onClick={() => openDiffReview(details.work_id)}
                >
                  <span>{branch}</span>
                </button>
              )}
              {files.map((p) => (
                <button
                  key={p}
                  type="button"
                  className="sd-file-chip"
                  onClick={() => openRepoFile(p)}
                >
                  <Icon name="folder" />
                  <span>{p}</span>
                </button>
              ))}
            </div>
          </div>
        )}

        {stats && stats.shift_count > 0 && (
          <div>
            <span className="sd-section-title">Execution economics</span>
            <dl className="sd-prop-list" style={{ marginBlockStart: 12 }}>
              <div className="sd-prop-row">
                <dt>Cycles</dt>
                <dd className="sd-tabular">{stats.shift_count}</dd>
              </div>
              <div className="sd-prop-row">
                <dt>Tokens</dt>
                <dd className="sd-tabular">
                  {formatCompactTokens(stats.total_input_tokens + stats.total_output_tokens)}
                </dd>
              </div>
              <div className="sd-prop-row">
                <dt>Cached</dt>
                <dd className="sd-tabular">{formatCompactTokens(stats.total_cached_tokens)}</dd>
              </div>
              <div className="sd-prop-row">
                <dt>Observed spend</dt>
                <dd className="sd-tabular">
                  {formatMinorAmount(stats.total_api_cost_minor, "USD", 6)}
                </dd>
              </div>
            </dl>
            {stats.last_shift_id && (
              <div style={{ marginBlockStart: 10 }}>
                <button
                  type="button"
                  className="sd-mini-btn"
                  onClick={() => openShiftTrace(stats.last_shift_id!, ownerId ?? undefined)}
                >
                  Inspect last cycle trace
                </button>
              </div>
            )}
          </div>
        )}
      </aside>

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
