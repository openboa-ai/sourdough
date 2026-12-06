import { useEffect, useMemo, useState } from "react";
import { EmptyResult, Icon } from "@openboa/yogurt";
import type { WorkItem, WorkViewMode } from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { approveWorkProposal, useCompany } from "../../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  extractWorkBranch,
  hasBoardOpenElicitation,
  isBoardEscalatedWork,
  isInternalPeerReview,
  normalizeAgentId,
} from "../../state/format";
import { SegmentedTabs } from "../../ui/SegmentedTabs";
import { WorkFlowGraph } from "../../ui/WorkFlowGraph";
import { WorkBoardView } from "./WorkBoardView";
import { WorkListView } from "./WorkListView";
import { WorkRoutinesView } from "./WorkRoutinesView";

/**
 * Consolidated Work OS Surface:
 * - `List`: Priority-grouped list with inline expandable parent -> child hierarchy
 * - `Board`: Carved -Z Kanban trays with raised +Z work cards
 * - `DAG`: Causal dependency graph (absorbed from removed Flow tab)
 * - `Routines`: Scheduled autonomous cadence table
 */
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

  const routeView: WorkViewMode =
    activeRoute.kind === "work" && activeRoute.view ? activeRoute.view : "list";
  const [view, setView] = useState<WorkViewMode>(routeView);
  const [query, setQuery] = useState("");
  const [ownerFilter, setOwnerFilter] = useState("all");
  const [healthFilter, setHealthFilter] = useState("all");
  const [updatingId, setUpdatingId] = useState<string | null>(null);
  const [pendingApproveItem, setPendingApproveItem] = useState<WorkItem | null>(null);

  useEffect(() => {
    if (activeRoute.kind === "work" && activeRoute.view) {
      setView(activeRoute.view);
    }
  }, [activeRoute]);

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

  const filteredIds = useMemo(
    () => new Set(filteredItems.map((i) => i.work_id)),
    [filteredItems],
  );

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

  const kanbanCols = useMemo(
    () => [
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
            (w.status === "needs_input" && !hasBoardOpenElicitation(w)) ||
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
    ],
    [data.agents, filteredItems],
  );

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
            { value: "board", label: "Board" },
            { value: "dag", label: "DAG" },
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
          <WorkRoutinesView
            timers={data.timers}
            agents={data.agents}
            workItems={data.workItems}
            shifts={data.shifts}
            activePauses={data.status?.active_pauses ?? []}
            onOpenEmployeeDesk={openEmployeeDesk}
          />
        ) : filteredItems.length === 0 ? (
          <div style={{ padding: 28 }}>
            <EmptyResult empty="No work items match the current filter." />
          </div>
        ) : view === "list" ? (
          <WorkListView
            groups={groups}
            workById={workById}
            childrenMap={childrenMap}
            filteredIds={filteredIds}
            agents={data.agents}
            allWork={data.workItems}
            shifts={data.shifts}
            activePauses={data.status?.active_pauses ?? []}
            updatingId={updatingId}
            hasMore={Boolean(data.workNextCursor)}
            onOpenWorkDetail={openWorkDetail}
            onOpenDiffReview={openDiffReview}
            onOpenEmployeeDesk={openEmployeeDesk}
            onTriageDecision={(item, next) => void handleTriageDecision(item, next)}
            onRequestApprove={setPendingApproveItem}
            onLoadMore={() => void loadMoreWork()}
          />
        ) : view === "dag" ? (
          <WorkFlowGraph
            items={filteredItems}
            agents={data.agents}
            shifts={data.shifts}
            activePauses={data.status?.active_pauses ?? []}
            onOpenWork={(id) => openWorkDetail(id)}
          />
        ) : (
          <WorkBoardView
            columns={kanbanCols}
            agents={data.agents}
            allWork={data.workItems}
            shifts={data.shifts}
            activePauses={data.status?.active_pauses ?? []}
            onOpenWorkDetail={openWorkDetail}
          />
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
