import { useEffect, useMemo, useState, type FormEvent } from "react";
import { EmptyResult, Icon, Notice, Progress } from "@openboa/yogurt";
import { AdminApiError } from "../api/client";
import type {
  BriefingItem,
  OutboxItem,
  RepoBranchItem,
  WorkEntryItem,
  WorkItem,
} from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { approveWorkProposal, useCompany } from "../state/companyStore";
import {
  cleanBriefingCopy,
  countBoardDecisions,
  extractRepoPaths,
  extractWorkBranch,
  extractWorkFiles,
  formatRelativeNs,
  getBoardOpenElicitations,
  humanActorName,
  humanOutcomeStatus,
  humanWorkHealth,
  isBoardEscalatedWork,
  normalizeAgentId,
} from "../state/format";
import { MarkdownRenderer } from "../ui/MarkdownRenderer";
import { AgentGlyph } from "../ui/AgentGlyph";
import { AgentRelay } from "../ui/AgentRelay";
import { deriveAvatarStateForAgent, deriveWorkRelaySteps } from "../state/graph";
import { SegmentedTabs } from "../ui/SegmentedTabs";
import { StatusDot } from "../ui/StatusDot";

type BriefingsFilter = "all" | "decisions" | "updates" | "outcomes";

type InboxEntry =
  | { kind: "approval"; id: string; work: WorkItem; atNs: number }
  | { kind: "elicitation"; id: string; work: WorkItem; entry: WorkEntryItem; atNs: number }
  | { kind: "outbox"; id: string; outbox: OutboxItem; atNs: number }
  | { kind: "branch"; id: string; branch: RepoBranchItem; atNs: number }
  | { kind: "briefing"; id: string; briefing: BriefingItem; atNs: number };

export function BriefingsWorkspace() {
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

  const [filter, setFilter] = useState<BriefingsFilter>("all");
  const initialSelected =
    activeRoute.kind === "briefings" ? activeRoute.selectedId ?? null : null;
  const [selectedId, setSelectedId] = useState<string | null>(initialSelected);
  const [replyDraft, setReplyDraft] = useState("");
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const [feedbackDraft, setFeedbackDraft] = useState("");
  const [conflictHint, setConflictHint] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmApproveWork, setConfirmApproveWork] = useState<WorkItem | null>(null);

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

  // Unified list including ALL 4 decision sources + briefings (100% parity with sidebar count!)
  const allEntries = useMemo<InboxEntry[]>(() => {
    const decisions: InboxEntry[] = [];

    for (const w of data.workItems) {
      if (isBoardEscalatedWork(w, data.agents)) {
        decisions.push({
          kind: "approval",
          id: `approval:${w.work_id}`,
          work: w,
          atNs: w.updated_at_ns ?? w.created_at_ns ?? 0,
        });
      }
      for (const el of getBoardOpenElicitations(w)) {
        decisions.push({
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
        decisions.push({
          kind: "outbox",
          id: `outbox:${o.outbox_id}`,
          outbox: o,
          atNs: 0,
        });
      }
    }
    for (const b of data.repoBranches) {
      if (b.kind === "consolidation" || b.kind === "conflict") {
        decisions.push({
          kind: "branch",
          id: `branch:${b.name}`,
          branch: b,
          atNs: b.timestamp_ns,
        });
      }
    }

    const briefings: InboxEntry[] = data.briefings.map((b) => ({
      kind: "briefing",
      id: `briefing:${b.entry_id}`,
      briefing: b,
      atNs: b.created_at_ns,
    }));

    return [...decisions, ...briefings];
  }, [data.agents, data.briefings, data.outbox, data.repoBranches, data.workItems]);

  const visibleEntries = useMemo(() => {
    return allEntries.filter((entry) => {
      if (filter === "decisions") {
        return entry.kind !== "briefing";
      }
      if (filter === "outcomes") {
        return entry.kind === "briefing" && entry.briefing.entry_kind === "outcome";
      }
      if (filter === "updates") {
        return entry.kind === "briefing";
      }
      return true;
    });
  }, [allEntries, filter]);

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

  // Keyboard triage across ALL visible items including elicitations; 'a' opens ConsequenceConfirmDialog!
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
    const conn = data.connectors.find((c) => c.connector_id === o.connector_id);
    if (!conn) return;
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
      await client.resolveOutbox(o.outbox_id, outcome, "Resolved from Briefings inbox");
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
      {/* Left 340px Unified Inbox Rail */}
      <aside className="sd-split-list-col" aria-label="Briefings and decisions list">
        <div className="sd-split-list-head" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          <SegmentedTabs
            label="Briefings filter"
            size="compact"
            value={filter}
            onChange={setFilter}
            options={[
              { value: "all", label: "All", count: allEntries.length },
              { value: "decisions", label: "Decisions", count: totalDecisionsCount },
              { value: "updates", label: "Updates" },
              { value: "outcomes", label: "Outcomes" },
            ]}
          />
          <Progress
            label="Decision triage queue"
            presentation="segmented"
            segments={12}
            value={
              allEntries.length === 0
                ? 100
                : Math.round(((allEntries.length - totalDecisionsCount) / allEntries.length) * 100)
            }
            max={100}
            valueLabel={
              totalDecisionsCount === 0
                ? "Clear"
                : `${totalDecisionsCount} pending`
            }
          />
        </div>

        <div className="sd-split-list-scroll">
          {visibleEntries.length === 0 ? (
            <div style={{ padding: 24 }}>
              <EmptyResult empty="Inbox clear — no items in this view." />
            </div>
          ) : (
            visibleEntries.map((entry) => {
              const selected = activeEntry?.id === entry.id;
              if (entry.kind === "approval") {
                const owner = humanActorName(entry.work.assignee_id, data.agents);
                const branch = extractWorkBranch(entry.work);
                return (
                  <button
                    key={entry.id}
                    type="button"
                    className="sd-inbox-item"
                    data-selected={selected ? "true" : "false"}
                    onClick={() => setSelectedId(entry.id)}
                  >
                    <div className="sd-inbox-item-top">
                      <span className="sd-signoff-tag">
                        <span className="sd-signal-pip" aria-hidden="true" />
                        <span>Sign-off</span>
                      </span>
                      <span>{owner}</span>
                    </div>
                    <span className="sd-inbox-item-title">{entry.work.title}</span>
                    <span className="sd-inbox-item-sub">
                      {branch ? branch : `v${entry.work.version} · Ready for review`}
                    </span>
                  </button>
                );
              }
              if (entry.kind === "elicitation") {
                const author = humanActorName(entry.entry.author_id, data.agents);
                return (
                  <button
                    key={entry.id}
                    type="button"
                    className="sd-inbox-item"
                    data-selected={selected ? "true" : "false"}
                    onClick={() => setSelectedId(entry.id)}
                  >
                    <div className="sd-inbox-item-top">
                      <span className="sd-signoff-tag">
                        <span className="sd-signal-pip" aria-hidden="true" />
                        <span>Question</span>
                      </span>
                      <span>{author}</span>
                    </div>
                    <span className="sd-inbox-item-title">{entry.work.title}</span>
                    <span className="sd-inbox-item-sub">
                      {cleanBriefingCopy(entry.entry.body)}
                    </span>
                  </button>
                );
              }
              if (entry.kind === "outbox") {
                return (
                  <button
                    key={entry.id}
                    type="button"
                    className="sd-inbox-item"
                    data-selected={selected ? "true" : "false"}
                    onClick={() => setSelectedId(entry.id)}
                  >
                    <div className="sd-inbox-item-top">
                      <StatusDot tone="danger" label="External hold" />
                      <span className="sd-tabular">{formatRelativeNs(entry.atNs)}</span>
                    </div>
                    <span className="sd-inbox-item-title">{entry.outbox.action_name}</span>
                    <span className="sd-inbox-item-sub">Outcome unknown — reconcile required</span>
                  </button>
                );
              }
              if (entry.kind === "branch") {
                return (
                  <button
                    key={entry.id}
                    type="button"
                    className="sd-inbox-item"
                    data-selected={selected ? "true" : "false"}
                    onClick={() => setSelectedId(entry.id)}
                  >
                    <div className="sd-inbox-item-top">
                      <StatusDot tone="danger" label="Branch conflict" />
                      <span className="sd-tabular">{formatRelativeNs(entry.atNs)}</span>
                    </div>
                    <span className="sd-inbox-item-title sd-mono">{entry.branch.name}</span>
                    <span className="sd-inbox-item-sub">{entry.branch.subject}</span>
                  </button>
                );
              }
              const b = entry.briefing;
              const author = humanActorName(b.author_id, data.agents);
              const health = humanWorkHealth(b.health);
              const outcome = b.entry_kind === "outcome" ? humanOutcomeStatus(b.outcome_status) : null;
              return (
                <button
                  key={entry.id}
                  type="button"
                  className="sd-inbox-item"
                  data-selected={selected ? "true" : "false"}
                  onClick={() => setSelectedId(entry.id)}
                >
                  <div className="sd-inbox-item-top">
                    <StatusDot
                      tone={outcome?.tone ?? health?.tone ?? "neutral"}
                      label={outcome?.label ?? health?.label ?? "Briefing"}
                    />
                    <span className="sd-tabular">{formatRelativeNs(b.created_at_ns)}</span>
                  </div>
                  <span className="sd-inbox-item-title">{b.work_title}</span>
                  <span className="sd-inbox-item-sub">
                    {author} · {cleanBriefingCopy(b.body)}
                  </span>
                </button>
              );
            })
          )}
          {data.briefingsNextCursor && (
            <div style={{ padding: 12 }}>
              <button
                type="button"
                className="sd-mini-btn"
                onClick={() => void loadMoreBriefings()}
              >
                Load older briefings
              </button>
            </div>
          )}
        </div>
      </aside>

      {/* Right Full-Context Reading & Decision Stage */}
      <section className="sd-split-detail-col" aria-label="Selected briefing or decision">
        {!activeEntry ? (
          <div className="sd-split-detail-scroll">
            <EmptyResult empty="Select an item on the left to inspect and act." />
          </div>
        ) : activeEntry.kind === "approval" ? (
          <div className="sd-split-detail-scroll">
            <div className="sd-stage-narrow">
              <div className="sd-section-head">
                <span className="sd-signoff-tag sd-signoff-tag-detail">
                  <span className="sd-signal-pip" aria-hidden="true" />
                  <span>
                    Board sign-off · Proposed by {humanActorName(activeEntry.work.assignee_id, data.agents)} · v{activeEntry.work.version}
                  </span>
                </span>
                <button
                  type="button"
                  className="sd-link-btn"
                  onClick={() => openWorkDetail(activeEntry.work.work_id)}
                >
                  Open full work
                </button>
              </div>

              <h1 className="sd-md-h1">{activeEntry.work.title}</h1>

              {activeEntry.work.description && (
                <MarkdownRenderer content={activeEntry.work.description} />
              )}

              <dl className="sd-impact-dl">
                <dt>What changes</dt>
                <dd>
                  {extractWorkBranch(activeEntry.work)
                    ? `Atomically merges ${extractWorkBranch(activeEntry.work)} into main before marking complete.`
                    : "Marks deliverable approved and unblocks dependent company work."}
                </dd>
                <dt>Stays untouched</dt>
                <dd>
                  Charter guardrails, unrelated branches, and financial ledger entries continue
                  as-is.
                </dd>
              </dl>

              {extractWorkFiles(activeEntry.work).length > 0 && (
                <div className="sd-file-chip-row">
                  {extractWorkFiles(activeEntry.work).map((path) => (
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
              )}

              {conflictHint && (
                <Notice
                  tone="danger"
                  title="Merge conflict on main"
                  action={
                    <button
                      type="button"
                      className="sd-mini-btn"
                      disabled={busy}
                      onClick={() =>
                        void handleRequestChanges(
                          activeEntry.work,
                          `Rebase ${extractWorkBranch(activeEntry.work) ?? "branch"} onto latest main before resubmitting.`,
                        )
                      }
                    >
                      Send back to {humanActorName(activeEntry.work.assignee_id, data.agents)} to rebase
                    </button>
                  }
                >
                  {conflictHint}
                </Notice>
              )}

              {feedbackOpen && (
                <div className="sd-card-block">
                  <label className="sd-label" htmlFor="briefing-feedback-input">
                    Revision feedback
                  </label>
                  <textarea
                    id="briefing-feedback-input"
                    className="sd-native-textarea"
                    rows={3}
                    placeholder="Describe what needs to change before approval…"
                    value={feedbackDraft}
                    onChange={(e) => setFeedbackDraft(e.target.value)}
                  />
                  <div className="sd-section-actions">
                    <button
                      type="button"
                      className="sd-mini-btn"
                      onClick={() => setFeedbackOpen(false)}
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      className="sd-mini-btn"
                      data-tone="brand"
                      disabled={busy || !feedbackDraft.trim()}
                      onClick={() => void handleRequestChanges(activeEntry.work)}
                    >
                      Send feedback
                    </button>
                  </div>
                </div>
              )}

              <div className="sd-relay-banner">
                <AgentRelay
                  steps={deriveWorkRelaySteps({
                    work: activeEntry.work,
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

              <div className="sd-briefing-telemetry" aria-label="Proposal verification telemetry">
                <div>
                  <div className="sd-coord-cap">PROPOSED BY</div>
                  <div style={{ display: "inline-flex", alignItems: "center", gap: 6, marginTop: 4 }}>
                    {normalizeAgentId(activeEntry.work.assignee_id) && (
                      <AgentGlyph
                        agentId={normalizeAgentId(activeEntry.work.assignee_id)!}
                        agents={data.agents}
                        state={deriveAvatarStateForAgent(
                          activeEntry.work.assignee_id,
                          data.workItems,
                          data.shifts,
                          data.status?.active_pauses ?? [],
                          data.agents,
                        )}
                        size={24}
                        showOrbit={false}
                      />
                    )}
                    <span className="sd-telemetry-val">
                      {humanActorName(activeEntry.work.assignee_id, data.agents)}
                    </span>
                  </div>
                </div>
                <div>
                  <div className="sd-coord-cap">PRIORITY · REVISION</div>
                  <div className="sd-telemetry-val" style={{ marginTop: 4 }}>
                    P{activeEntry.work.priority} · v{activeEntry.work.version}
                  </div>
                </div>
                <div>
                  <div className="sd-coord-cap">DELIVERABLES</div>
                  <div className="sd-telemetry-val" style={{ marginTop: 4 }}>
                    {extractWorkFiles(activeEntry.work).length} file
                    {extractWorkFiles(activeEntry.work).length === 1 ? "" : "s"}
                    {extractWorkBranch(activeEntry.work) ? " · staged" : ""}
                  </div>
                </div>
                <div>
                  <div className="sd-coord-cap">BLAST RADIUS</div>
                  <div className="sd-telemetry-val" style={{ marginTop: 4 }}>
                    {(activeEntry.work.dependents?.length ?? 0) > 0
                      ? `Unblocks ${activeEntry.work.dependents!.length}`
                      : "Isolated"}
                  </div>
                </div>
              </div>

              {activeEntry.work.expected_outcome && (
                <div className="sd-card-block" style={{ padding: "12px 14px", marginTop: 12 }}>
                  <span className="sd-coord-cap">EXPECTED OUTCOME</span>
                  <p style={{ margin: "4px 0 0", fontSize: 13, color: "var(--yg-text)" }}>
                    {activeEntry.work.expected_outcome}
                  </p>
                </div>
              )}

              <div className="sd-attention-foot">
                <div className="sd-section-actions">
                  {extractWorkBranch(activeEntry.work) && (
                    <button
                      type="button"
                      className="sd-mini-btn"
                      onClick={() => openDiffReview(activeEntry.work.work_id)}
                    >
                      Review full diff
                    </button>
                  )}
                  <button
                    type="button"
                    className="sd-link-btn"
                    onClick={() =>
                      openDirectCeo({
                        contextLabel: activeEntry.work.title,
                        initialText: `Regarding "${activeEntry.work.title}": `,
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
                    onClick={() => setFeedbackOpen((prev) => !prev)}
                  >
                    Request changes (r)
                  </button>
                  <button
                    type="button"
                    className="sd-mini-btn"
                    data-tone="inverse"
                    disabled={busy}
                    onClick={() => setConfirmApproveWork(activeEntry.work)}
                  >
                    {extractWorkBranch(activeEntry.work) ? "Merge & Approve (a)" : "Approve (a)"}
                  </button>
                </div>
              </div>
            </div>
          </div>
        ) : activeEntry.kind === "elicitation" ? (
          <>
            <div className="sd-split-detail-scroll">
              <div className="sd-stage-narrow">
                <div className="sd-section-head">
                  <StatusDot
                    tone="warning"
                    label={`Question awaiting input · Asked by ${humanActorName(activeEntry.entry.author_id, data.agents)}`}
                  />
                  <button
                    type="button"
                    className="sd-link-btn"
                    onClick={() => openWorkDetail(activeEntry.work.work_id)}
                  >
                    Open full work
                  </button>
                </div>
                <h1 className="sd-md-h1">{activeEntry.work.title}</h1>
                <MarkdownRenderer content={cleanBriefingCopy(activeEntry.entry.body)} />

                <div className="sd-briefing-telemetry" data-cols="3" aria-label="Question context telemetry">
                  <div>
                    <div className="sd-coord-cap">ASKED BY</div>
                    <div style={{ display: "inline-flex", alignItems: "center", gap: 6, marginTop: 4 }}>
                      {normalizeAgentId(activeEntry.entry.author_id) && (
                        <AgentGlyph
                          agentId={normalizeAgentId(activeEntry.entry.author_id)!}
                          agents={data.agents}
                          size={24}
                          state="waiting"
                          showOrbit={false}
                        />
                      )}
                      <span className="sd-telemetry-val">
                        {humanActorName(activeEntry.entry.author_id, data.agents)}
                      </span>
                    </div>
                  </div>
                  <div>
                    <div className="sd-coord-cap">WORK STATE</div>
                    <div className="sd-telemetry-val" style={{ marginTop: 4 }}>
                      Paused · waiting on reply
                    </div>
                  </div>
                  <div>
                    <div className="sd-coord-cap">PRIORITY</div>
                    <div className="sd-telemetry-val" style={{ marginTop: 4 }}>
                      P{activeEntry.work.priority}
                    </div>
                  </div>
                </div>
              </div>
            </div>
            <form
              className="sd-detail-composer"
              onSubmit={(e) =>
                void handleSubmitReply(
                  e,
                  activeEntry.work.work_id,
                  activeEntry.entry.entry_id,
                  `Answered question on "${activeEntry.work.title}" and resumed work.`,
                )
              }
            >
              <div className="sd-attention-reply-row">
                <input
                  type="text"
                  className="sd-native-input"
                  aria-label="Answer question to resume work"
                  placeholder={`Answer ${humanActorName(activeEntry.entry.author_id, data.agents)} to resume work…`}
                  value={replyDraft}
                  onChange={(e) => setReplyDraft(e.target.value)}
                />
                <button
                  type="submit"
                  className="sd-mini-btn"
                  data-tone="brand"
                  disabled={busy || !replyDraft.trim()}
                >
                  Answer &amp; resume
                </button>
              </div>
            </form>
          </>
        ) : activeEntry.kind === "outbox" ? (
          <div className="sd-split-detail-scroll">
            <div className="sd-stage-narrow">
              <StatusDot tone="danger" label="External action hold · outcome unknown" />
              <h1 className="sd-md-h1">{activeEntry.outbox.action_name}</h1>
              <p className="sd-muted-small">
                Idempotency key: <span className="sd-mono">{activeEntry.outbox.idempotency_key}</span>
              </p>
              <div className="sd-section-actions">
                <button
                  type="button"
                  className="sd-mini-btn"
                  data-tone="brand"
                  disabled={busy}
                  onClick={() => void handleReconcileOutbox(activeEntry.outbox)}
                >
                  Reconcile with connector
                </button>
                <button
                  type="button"
                  className="sd-mini-btn"
                  disabled={busy}
                  onClick={() => void handleResolveOutbox(activeEntry.outbox, "succeeded")}
                >
                  Mark succeeded
                </button>
                <button
                  type="button"
                  className="sd-mini-btn"
                  data-tone="danger"
                  disabled={busy}
                  onClick={() => void handleResolveOutbox(activeEntry.outbox, "failed")}
                >
                  Mark failed
                </button>
              </div>
            </div>
          </div>
        ) : activeEntry.kind === "branch" ? (
          <div className="sd-split-detail-scroll">
            <div className="sd-stage-narrow">
              <StatusDot tone="danger" label={`Escalation branch · ${activeEntry.branch.kind}`} />
              <h1 className="sd-md-h1 sd-mono">{activeEntry.branch.name}</h1>
              <p className="sd-md-para">{activeEntry.branch.subject}</p>
              <div className="sd-section-actions">
                <button
                  type="button"
                  className="sd-mini-btn"
                  data-tone="brand"
                  onClick={() => openRepoFile("CHARTER.md", "branches")}
                >
                  Inspect branch in Repository
                </button>
              </div>
            </div>
          </div>
        ) : (
          <>
            <div className="sd-split-detail-scroll">
              <div className="sd-stage-narrow">
                <div className="sd-section-head">
                  <div className="sd-agent-identity">
                    <AgentGlyph
                      agentId={normalizeAgentId(activeEntry.briefing.author_id) ?? "ceo"}
                      agents={data.agents}
                      state={deriveAvatarStateForAgent(
                        activeEntry.briefing.author_id,
                        data.workItems,
                        data.shifts,
                        data.status?.active_pauses ?? [],
                        data.agents,
                      )}
                      size={32}
                      showOrbit={false}
                    />
                    <div className="sd-agent-title-block">
                      <span className="sd-label">
                        {humanActorName(activeEntry.briefing.author_id, data.agents)}
                      </span>
                      <span className="sd-muted-small">
                        {activeEntry.briefing.entry_kind.replace(/_/g, " ")} ·{" "}
                        {formatRelativeNs(activeEntry.briefing.created_at_ns)}
                      </span>
                    </div>
                  </div>
                  <button
                    type="button"
                    className="sd-link-btn"
                    onClick={() => openWorkDetail(activeEntry.briefing.work_id)}
                  >
                    Open work
                  </button>
                </div>

                <h1 className="sd-md-h1">{activeEntry.briefing.work_title}</h1>
                <MarkdownRenderer content={cleanBriefingCopy(activeEntry.briefing.body)} />

                {extractRepoPaths(
                  `${activeEntry.briefing.body} ${(activeEntry.briefing.links ?? []).join(" ")}`,
                ).length > 0 && (
                  <div className="sd-file-chip-row">
                    {extractRepoPaths(
                      `${activeEntry.briefing.body} ${(activeEntry.briefing.links ?? []).join(" ")}`,
                    ).map((path) => (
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
                )}

                {activeEntry.briefing.replies.length > 0 && (
                  <div className="sd-card-block">
                    <span className="sd-section-title">
                      Thread ({activeEntry.briefing.replies.length})
                    </span>
                    {activeEntry.briefing.replies.map((rep) => (
                      <div key={rep.entry_id} className="sd-policy-rule-row">
                        <div style={{ flex: 1 }}>
                          <div className="sd-attention-top">
                            <span className="sd-label">
                              {humanActorName(rep.author_id, data.agents)}
                            </span>
                            <span className="sd-muted-small sd-tabular">
                              {formatRelativeNs(rep.created_at_ns)}
                            </span>
                          </div>
                          <MarkdownRenderer content={rep.body} compact />
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>

            <form
              className="sd-detail-composer"
              onSubmit={(e) =>
                void handleSubmitReply(
                  e,
                  activeEntry.briefing.work_id,
                  activeEntry.briefing.entry_id,
                  `Replied on "${activeEntry.briefing.work_title}".`,
                )
              }
            >
              <div className="sd-attention-reply-row">
                <input
                  type="text"
                  className="sd-native-input"
                  aria-label="Reply on briefing"
                  placeholder="Reply in thread (queues cleanly for next cycle)…"
                  value={replyDraft}
                  onChange={(e) => setReplyDraft(e.target.value)}
                />
                <button
                  type="submit"
                  className="sd-mini-btn"
                  data-tone="brand"
                  disabled={busy || !replyDraft.trim()}
                >
                  Reply
                </button>
              </div>
            </form>
          </>
        )}

        <footer className="sd-kbd-legend" aria-label="Keyboard shortcuts">
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">J</span>
            <span className="sd-kbd-key">K</span>
            Navigate
          </span>
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">A</span>
            Approve
          </span>
          <span className="sd-kbd-legend-item">
            <span className="sd-kbd-key">R</span>
            Request changes
          </span>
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
