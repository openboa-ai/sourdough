import { useMemo, useState } from "react";
import { EmptyResult, Icon, Progress } from "@openboa/yogurt";
import type { WorkItem, WorkViewMode } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { approveWorkProposal, useCompany } from "../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  extractWorkBranch,
  formatCompactTokens,
  formatFutureRelativeNs,
  formatNsDateTime,
  hasBoardOpenElicitation,
  humanActorName,
  humanCron,
  humanOutcomeStatus,
  humanWorkHealth,
  humanWorkStatus,
  isBoardEscalatedWork,
  isInternalPeerReview,
  normalizeAgentId,
} from "../state/format";
import { AgentGlyph } from "../ui/AgentGlyph";
import { deriveAvatarStateForAgent } from "../state/graph";
import { SegmentedTabs } from "../ui/SegmentedTabs";
import { StatusDot } from "../ui/StatusDot";
import { WorkFlowGraph } from "../ui/WorkFlowGraph";

export function WorkWorkspace() {
  const {
    client,
    data,
    activeRoute,
    openWorkDetail,
    openDiffReview,
    openEmployeeDesk,
    loadMoreWork,
    refreshAll,
    pushToast,
  } = useCompany();

  const initialView: WorkViewMode =
    activeRoute.kind === "work" && activeRoute.view ? activeRoute.view : "list";
  const [view, setView] = useState<WorkViewMode>(initialView);
  const [query, setQuery] = useState("");
  const [ownerFilter, setOwnerFilter] = useState("all");
  const [healthFilter, setHealthFilter] = useState("all");
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({});
  const [updatingId, setUpdatingId] = useState<string | null>(null);
  const [pendingApproveItem, setPendingApproveItem] = useState<WorkItem | null>(null);

  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);

  const workById = useMemo(
    () => new Map(data.workItems.map((w) => [w.work_id, w])),
    [data.workItems],
  );

  const childrenMap = useMemo(() => {
    const map = new Map<string, WorkItem[]>();
    for (const item of data.workItems) {
      if (item.parent_id) {
        const list = map.get(item.parent_id) ?? [];
        list.push(item);
        map.set(item.parent_id, list);
      }
    }
    return map;
  }, [data.workItems]);

  const filteredItems = useMemo(() => {
    const q = query.trim().toLowerCase();
    return data.workItems.filter((item) => {
      if (ownerFilter !== "all" && normalizeAgentId(item.assignee_id) !== ownerFilter) {
        return false;
      }
      if (healthFilter !== "all" && item.health !== healthFilter) {
        return false;
      }
      if (q) {
        const haystack = `${item.title} ${item.description ?? ""} ${item.work_id}`.toLowerCase();
        if (!haystack.includes(q)) return false;
      }
      return true;
    });
  }, [data.workItems, healthFilter, ownerFilter, query]);

  const groups = useMemo(() => {
    const needsDecision: WorkItem[] = [];
    const triage: WorkItem[] = [];
    const blocked: WorkItem[] = [];
    const active: WorkItem[] = [];
    const done: WorkItem[] = [];

    for (const w of filteredItems) {
      if (isBoardEscalatedWork(w, data.agents) || hasBoardOpenElicitation(w)) {
        needsDecision.push(w);
      } else if (w.status === "triage") {
        triage.push(w);
      } else if (w.status === "blocked") {
        blocked.push(w);
      } else if (w.status === "done" || w.status === "cancelled") {
        done.push(w);
      } else {
        active.push(w);
      }
    }
    return [
      { id: "decision", label: "Needs Board decision", tone: "warning" as const, items: needsDecision },
      { id: "triage", label: "Triage", tone: "warning" as const, items: triage },
      { id: "blocked", label: "Blocked", tone: "danger" as const, items: blocked },
      { id: "active", label: "Active & peer review", tone: "brand" as const, items: active },
      { id: "done", label: "Completed & outcomes", tone: "success" as const, items: done },
    ].filter((g) => g.items.length > 0);
  }, [data.agents, filteredItems]);

  const treeRoots = useMemo(() => {
    const visibleIds = new Set(filteredItems.map((i) => i.work_id));
    return filteredItems.filter((item) => !item.parent_id || !visibleIds.has(item.parent_id));
  }, [filteredItems]);

  const kanbanCols = useMemo(() => {
    return [
      {
        id: "triage",
        label: "Triage & Open",
        items: filteredItems.filter((w) => w.status === "triage" || w.status === "open"),
      },
      {
        id: "progress",
        label: "In Progress & Peer Review",
        items: filteredItems.filter(
          (w) =>
            w.status === "in_progress" ||
            w.status === "blocked" ||
            isInternalPeerReview(w, data.agents),
        ),
      },
      {
        id: "decision",
        label: "Needs Board Decision",
        items: filteredItems.filter(
          (w) => isBoardEscalatedWork(w, data.agents) || hasBoardOpenElicitation(w),
        ),
      },
      {
        id: "done",
        label: "Completed",
        items: filteredItems.filter((w) => w.status === "done" || w.status === "cancelled"),
      },
    ];
  }, [data.agents, filteredItems]);

  const handleTriageDecision = async (item: WorkItem, nextStatus: "open" | "cancelled") => {
    if (!client) return;
    setUpdatingId(item.work_id);
    try {
      await client.callAction("work.update", {
        work_id: item.work_id,
        expected_version: item.version,
        status: nextStatus,
      });
      pushToast(
        nextStatus === "open"
          ? `Accepted "${item.title}" into active work.`
          : `Declined "${item.title}".`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update work item.");
    } finally {
      setUpdatingId(null);
    }
  };

  const handleApproveConfirmed = async (item: WorkItem) => {
    if (!client) return;
    setUpdatingId(item.work_id);
    try {
      const { publishedBranch } = await approveWorkProposal(client, item);
      pushToast(
        publishedBranch
          ? `Merged ${publishedBranch} and approved "${item.title}".`
          : `Approved "${item.title}".`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not approve deliverable.");
    } finally {
      setUpdatingId(null);
    }
  };

  const renderWorkRow = (item: WorkItem, indent: 0 | 1 = 0) => {
    const statusInfo = hasBoardOpenElicitation(item)
      ? { label: "Needs input", tone: "warning" as const }
      : isInternalPeerReview(item, data.agents)
        ? { label: "Peer review", tone: "neutral" as const }
        : humanWorkStatus(item.status);
    const healthInfo = humanWorkHealth(item.health);
    const outcomeInfo = humanOutcomeStatus(item.outcome_status);
    const branch = extractWorkBranch(item);
    const isBoardApproval = isBoardEscalatedWork(item, data.agents);
    const ownerId = normalizeAgentId(item.assignee_id);
    const ownerName = humanActorName(item.assignee_id, data.agents);
    const reviewerName = item.reviewer_id ? humanActorName(item.reviewer_id, data.agents) : null;
    const parent = item.parent_id ? workById.get(item.parent_id) : null;
    const kids = childrenMap.get(item.work_id) ?? [];
    const doneKids = kids.filter((k) => k.status === "done").length;
    const childPct = kids.length > 0 ? Math.round((doneKids / kids.length) * 100) : null;
    const totalTokens =
      (item.execution_stats?.total_input_tokens ?? 0) +
      (item.execution_stats?.total_output_tokens ?? 0);
    const blockedCount = item.blocked_by_count ?? item.blocked_by?.length ?? 0;

    return (
      <div
        key={item.work_id}
        className="sd-work-row"
        data-indent={indent}
        role="button"
        tabIndex={0}
        onClick={() => openWorkDetail(item.work_id)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            openWorkDetail(item.work_id);
          }
        }}
      >
        <div className="sd-work-row-left">
          <StatusDot tone={statusInfo.tone} />
          <span className="sd-prio-tag" data-p={item.priority}>
            P{item.priority}
          </span>
          <div className="sd-work-row-text">
            <span className="sd-work-row-title">{item.title}</span>
            <div className="sd-work-row-sub">
              <span>{item.kind === "initiative" ? "Initiative" : statusInfo.label}</span>
              {isInternalPeerReview(item, data.agents) && reviewerName && (
                <span>
                  {ownerName} → {reviewerName} (peer review)
                </span>
              )}
              {parent && indent === 0 && <span>Under {parent.title}</span>}
              {blockedCount > 0 && (
                <StatusDot tone="danger" label={`Blocked by ${blockedCount}`} />
              )}
              {(item.dependents?.length ?? 0) > 0 && (
                <span className="sd-runtime-chip">unblocks {item.dependents!.length}</span>
              )}
              {branch && !isBoardApproval && (
                <span className="sd-muted-small">Changes staged</span>
              )}
            </div>
            {item.status === "in_progress" && (
              <div className="sd-scan-rail" style={{ maxInlineSize: 160, marginTop: 4 }} aria-hidden="true">
                <span className="sd-scan-rail-bar" />
              </div>
            )}
          </div>
        </div>

        <div className="sd-work-row-right" onClick={(e) => e.stopPropagation()}>
          {childPct !== null && (
            <div className="sd-seg-inline sd-seg-compact">
              <div className="sd-seg-inline-bar">
                <Progress
                  label={`Sub-items ${doneKids}/${kids.length}`}
                  presentation="segmented"
                  segments={8}
                  value={childPct}
                  max={100}
                />
              </div>
              <span className="sd-muted-small sd-mono sd-tabular">
                {doneKids}/{kids.length}
              </span>
            </div>
          )}
          {healthInfo && <StatusDot tone={healthInfo.tone} label={healthInfo.label} />}
          {outcomeInfo && <StatusDot tone={outcomeInfo.tone} label={outcomeInfo.label} />}
          {totalTokens > 0 && (
            <span className="sd-muted-small sd-tabular">{formatCompactTokens(totalTokens)} tok</span>
          )}
          {ownerId && (
            <button
              type="button"
              className="sd-link-btn"
              title={`Open ${ownerName}'s desk`}
              onClick={() => openEmployeeDesk(ownerId)}
            >
              <AgentGlyph
                agentId={ownerId}
                agents={data.agents}
                state={deriveAvatarStateForAgent(
                  ownerId,
                  data.workItems,
                  data.shifts,
                  data.status?.active_pauses ?? [],
                  data.agents,
                )}
                size={22}
                showOrbit={false}
              />
              <span>{ownerName}</span>
            </button>
          )}
          {item.status === "triage" && (
            <>
              <button
                type="button"
                className="sd-mini-btn"
                data-tone="brand"
                disabled={updatingId === item.work_id}
                onClick={() => void handleTriageDecision(item, "open")}
              >
                Accept
              </button>
              <button
                type="button"
                className="sd-mini-btn"
                disabled={updatingId === item.work_id}
                onClick={() => void handleTriageDecision(item, "cancelled")}
              >
                Decline
              </button>
            </>
          )}
          {isBoardApproval && (
            <>
              {branch && (
                <button
                  type="button"
                  className="sd-mini-btn"
                  onClick={() => openDiffReview(item.work_id)}
                >
                  Review diff
                </button>
              )}
              <button
                type="button"
                className="sd-mini-btn"
                data-tone="inverse"
                disabled={updatingId === item.work_id}
                onClick={() => setPendingApproveItem(item)}
              >
                {branch ? "Merge & Approve" : "Approve"}
              </button>
            </>
          )}
        </div>
      </div>
    );
  };

  return (
    <>
      <div className="sd-toolbar">
        <SegmentedTabs
          label="Work view mode"
          size="compact"
          value={view}
          onChange={setView}
          options={[
            { value: "list", label: "List", count: filteredItems.length },
            { value: "tree", label: "Tree", count: treeRoots.length },
            { value: "board", label: "Board" },
            { value: "flow", label: "Flow" },
            { value: "routines", label: "Routines", count: data.timers.length },
          ]}
        />

        {view !== "routines" && (
          <div className="sd-toolbar-filters">
            <label className="sd-search-inline">
              <Icon name="search" />
              <input
                type="search"
                aria-label="Filter work items"
                placeholder="Filter work…"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </label>
            <select
              aria-label="Filter by owner"
              className="sd-filter-select"
              value={ownerFilter}
              onChange={(e) => setOwnerFilter(e.target.value)}
            >
              <option value="all">All owners</option>
              {activeAgents.map((a) => (
                <option key={a.agent_id} value={a.agent_id}>
                  {agentDisplayName(a)}
                </option>
              ))}
            </select>
            <select
              aria-label="Filter by health"
              className="sd-filter-select"
              value={healthFilter}
              onChange={(e) => setHealthFilter(e.target.value)}
            >
              <option value="all">All health</option>
              <option value="on_track">On track</option>
              <option value="at_risk">At risk</option>
              <option value="off_track">Off track</option>
            </select>
          </div>
        )}
      </div>

      <div className="sd-work-scroll">
        {view === "routines" ? (
          data.timers.length === 0 ? (
            <div style={{ padding: 32 }}>
              <EmptyResult empty="No scheduled routines configured yet." />
            </div>
          ) : (
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">Routine</th>
                  <th scope="col">Owner</th>
                  <th scope="col">Cadence</th>
                  <th scope="col">Next Wake</th>
                  <th scope="col">Status</th>
                </tr>
              </thead>
              <tbody>
                {data.timers.map((t) => {
                  const ownerId = normalizeAgentId(t.agent_id);
                  const rel = formatFutureRelativeNs(t.due_at_ns);
                  return (
                    <tr
                      key={t.timer_id}
                      data-clickable={ownerId ? "true" : undefined}
                      onClick={() => ownerId && openEmployeeDesk(ownerId)}
                    >
                      <td>
                        <span className="sd-label">{t.label || t.kind}</span>
                        <span className="sd-acct-subcode">{t.kind}</span>
                      </td>
                      <td>
                        <div className="sd-agent-identity">
                          {ownerId && (
                            <AgentGlyph
                              agentId={ownerId}
                              agents={data.agents}
                              state={deriveAvatarStateForAgent(
                                ownerId,
                                data.workItems,
                                data.shifts,
                                data.status?.active_pauses ?? [],
                                data.agents,
                              )}
                              size={24}
                              showOrbit={false}
                            />
                          )}
                          <span>{humanActorName(t.agent_id, data.agents)}</span>
                        </div>
                      </td>
                      <td className="sd-tabular">{humanCron(t.cron_expr)}</td>
                      <td className="sd-tabular">
                        {formatNsDateTime(t.due_at_ns)}
                        {rel && <span className="sd-muted-small"> · {rel}</span>}
                      </td>
                      <td>
                        <StatusDot
                          tone={t.status === "active" ? "success" : "neutral"}
                          label={t.status === "active" ? "Active" : t.status}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )
        ) : filteredItems.length === 0 ? (
          <div style={{ padding: 32 }}>
            <EmptyResult empty="No work items match the current filter." />
          </div>
        ) : view === "list" ? (
          <>
            {groups.map((group) => {
              const isCollapsed = collapsedGroups[group.id] ?? false;
              return (
                <section key={group.id} className="sd-work-group">
                  <button
                    type="button"
                    className="sd-work-group-head"
                    aria-expanded={!isCollapsed}
                    onClick={() =>
                      setCollapsedGroups((prev) => ({ ...prev, [group.id]: !isCollapsed }))
                    }
                  >
                    <span className="sd-work-group-title">
                      <Icon name={isCollapsed ? "next" : "down"} />
                      <StatusDot tone={group.tone} />
                      <span>{group.label}</span>
                      <span className="sd-utab-count sd-tabular">{group.items.length}</span>
                    </span>
                  </button>
                  {!isCollapsed && group.items.map((item) => renderWorkRow(item, 0))}
                </section>
              );
            })}
            {data.workNextCursor && (
              <div style={{ padding: "16px 24px" }}>
                <button
                  type="button"
                  className="sd-mini-btn"
                  onClick={() => void loadMoreWork()}
                >
                  Load more work
                </button>
              </div>
            )}
          </>
        ) : view === "tree" ? (
          <section className="sd-work-group">
            {treeRoots.map((root) => {
              const kids = (childrenMap.get(root.work_id) ?? []).filter((k) =>
                filteredItems.some((f) => f.work_id === k.work_id),
              );
              return (
                <div key={root.work_id}>
                  {renderWorkRow(root, 0)}
                  {kids.map((child) => renderWorkRow(child, 1))}
                </div>
              );
            })}
          </section>
        ) : view === "flow" ? (
          <WorkFlowGraph
            items={filteredItems}
            agents={data.agents}
            shifts={data.shifts}
            activePauses={data.status?.active_pauses ?? []}
            onOpenWork={(id) => openWorkDetail(id)}
          />
        ) : (
          <div className="sd-kanban-grid">
            {kanbanCols.map((col) => (
              <section key={col.id} className="sd-kanban-col">
                <header className="sd-kanban-col-head">
                  <span>{col.label}</span>
                  <span className="sd-utab-count sd-tabular">{col.items.length}</span>
                </header>
                {col.items.map((item) => {
                  const ownerId = normalizeAgentId(item.assignee_id);
                  const health = humanWorkHealth(item.health);
                  return (
                    <button
                      key={item.work_id}
                      type="button"
                      className="sd-kanban-card"
                      onClick={() => openWorkDetail(item.work_id)}
                    >
                      <div className="sd-attention-top">
                        <span className="sd-prio-tag" data-p={item.priority}>
                          P{item.priority}
                        </span>
                        {health && <StatusDot tone={health.tone} label={health.label} />}
                      </div>
                      <span className="sd-label">{item.title}</span>
                      <div className="sd-attention-top">
                        <span className="sd-muted-small">
                          {humanActorName(item.assignee_id, data.agents)}
                        </span>
                        {ownerId && (
                          <AgentGlyph
                            agentId={ownerId}
                            agents={data.agents}
                            state={deriveAvatarStateForAgent(
                              ownerId,
                              data.workItems,
                              data.shifts,
                              data.status?.active_pauses ?? [],
                              data.agents,
                            )}
                            size={24}
                            showOrbit={false}
                          />
                        )}
                      </div>
                    </button>
                  );
                })}
              </section>
            ))}
          </div>
        )}
      </div>

      {pendingApproveItem && (
        <ConsequenceConfirmDialog
          open={Boolean(pendingApproveItem)}
          onOpenChange={(open) => {
            if (!open) setPendingApproveItem(null);
          }}
          title={
            extractWorkBranch(pendingApproveItem)
              ? `Merge & approve "${pendingApproveItem.title}"?`
              : `Approve "${pendingApproveItem.title}"?`
          }
          whatChanges={
            extractWorkBranch(pendingApproveItem)
              ? `Atomically merges ${extractWorkBranch(pendingApproveItem)} into main, marks work complete, and unblocks dependents.`
              : `Marks "${pendingApproveItem.title}" complete and unblocks dependent items.`
          }
          whatStaysUntouched="Unrelated branches, financial books, and active employee cycles remain untouched."
          confirmLabel={extractWorkBranch(pendingApproveItem) ? "Merge & Approve" : "Approve"}
          tone="brand"
          onConfirm={() => handleApproveConfirmed(pendingApproveItem)}
        />
      )}
    </>
  );
}
