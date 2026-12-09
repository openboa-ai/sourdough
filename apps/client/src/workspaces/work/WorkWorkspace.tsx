import { EmptyResult, SearchField, Select, Tabs } from "@openboa/yogurt";
import { useMemo, useState } from "react";
import type { AgentItem, ShiftItem, TimerItem, WorkItem, WorkViewMode } from "../../api/types";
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
import { WorkFlowGraph } from "../../ui/WorkFlowGraph";
import { type KanbanColumn, WorkBoardView } from "./WorkBoardView";
import { type WorkGroup, WorkListView } from "./WorkListView";
import { WorkRoutinesView } from "./WorkRoutinesView";

const HEALTH_FILTER_OPTIONS = [
  { id: "all", label: "All health" },
  { id: "on_track", label: "On track" },
  { id: "at_risk", label: "At risk" },
  { id: "off_track", label: "Off track" },
];

type WorkBucketId = "decision" | "triage" | "blocked" | "active" | "done";

function isWorkViewMode(value: string): value is WorkViewMode {
  return value === "list" || value === "board" || value === "dag" || value === "routines";
}

function matchesWorkFilters(
  item: WorkItem,
  ownerFilter: string,
  healthFilter: string,
  normalizedQuery: string,
): boolean {
  if (ownerFilter !== "all" && normalizeAgentId(item.assignee_id) !== ownerFilter) {
    return false;
  }
  if (healthFilter !== "all" && item.health !== healthFilter) {
    return false;
  }
  if (!normalizedQuery) return true;
  const haystack = `${item.title} ${item.description ?? ""} ${item.work_id}`.toLowerCase();
  return haystack.includes(normalizedQuery);
}

function classifyWorkBucket(item: WorkItem, agents: AgentItem[]): WorkBucketId {
  if (isBoardEscalatedWork(item, agents) || hasBoardOpenElicitation(item)) {
    return "decision";
  }
  if (item.status === "triage") return "triage";
  if (item.status === "blocked") return "blocked";
  if (item.status === "done" || item.status === "cancelled") return "done";
  return "active";
}

function buildWorkGroups(items: WorkItem[], agents: AgentItem[]): WorkGroup[] {
  const buckets: Record<WorkBucketId, WorkItem[]> = {
    decision: [],
    triage: [],
    blocked: [],
    active: [],
    done: [],
  };
  for (const w of items) {
    buckets[classifyWorkBucket(w, agents)].push(w);
  }
  const defs: WorkGroup[] = [
    { id: "decision", label: "Needs Board decision", tone: "warning", items: buckets.decision },
    { id: "triage", label: "Triage", tone: "warning", items: buckets.triage },
    { id: "blocked", label: "Blocked", tone: "danger", items: buckets.blocked },
    { id: "active", label: "Active & peer review", tone: "brand", items: buckets.active },
    { id: "done", label: "Completed & outcomes", tone: "success", items: buckets.done },
  ];
  return defs.filter((g) => g.items.length > 0);
}

function buildKanbanColumns(items: WorkItem[], agents: AgentItem[]): KanbanColumn[] {
  return [
    {
      id: "triage",
      label: "Triage & Open",
      items: items.filter((w) => w.status === "triage" || w.status === "open"),
    },
    {
      id: "progress",
      label: "In Progress & Peer Review",
      items: items.filter(
        (w) =>
          w.status === "in_progress" ||
          w.status === "blocked" ||
          (w.status === "needs_input" && !hasBoardOpenElicitation(w)) ||
          isInternalPeerReview(w, agents),
      ),
    },
    {
      id: "decision",
      label: "Needs Board Decision",
      items: items.filter((w) => isBoardEscalatedWork(w, agents) || hasBoardOpenElicitation(w)),
    },
    {
      id: "done",
      label: "Completed",
      items: items.filter((w) => w.status === "done" || w.status === "cancelled"),
    },
  ];
}

function WorkStageContent({
  view,
  filteredItems,
  groups,
  kanbanCols,
  workById,
  childrenMap,
  filteredIds,
  timers,
  agents,
  allWork,
  shifts,
  activePauses,
  updatingId,
  hasMore,
  onOpenWorkDetail,
  onOpenDiffReview,
  onOpenEmployeeDesk,
  onTriageDecision,
  onRequestApprove,
  onLoadMore,
}: {
  view: WorkViewMode;
  filteredItems: WorkItem[];
  groups: WorkGroup[];
  kanbanCols: KanbanColumn[];
  workById: Map<string, WorkItem>;
  childrenMap: Map<string, WorkItem[]>;
  filteredIds: Set<string>;
  timers: TimerItem[];
  agents: AgentItem[];
  allWork: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
  updatingId: string | null;
  hasMore: boolean;
  onOpenWorkDetail: (id: string) => void;
  onOpenDiffReview: (id: string) => void;
  onOpenEmployeeDesk: (agentId: string) => void;
  onTriageDecision: (item: WorkItem, next: "open" | "cancelled") => void;
  onRequestApprove: (item: WorkItem) => void;
  onLoadMore: () => void;
}) {
  if (view === "routines") {
    return (
      <WorkRoutinesView
        timers={timers}
        agents={agents}
        workItems={allWork}
        shifts={shifts}
        activePauses={activePauses}
        onOpenEmployeeDesk={onOpenEmployeeDesk}
      />
    );
  }
  if (filteredItems.length === 0) {
    return (
      <div className="sd-p-28">
        <EmptyResult empty="No work items match the current filter." />
      </div>
    );
  }
  if (view === "list") {
    return (
      <WorkListView
        groups={groups}
        workById={workById}
        childrenMap={childrenMap}
        filteredIds={filteredIds}
        agents={agents}
        allWork={allWork}
        shifts={shifts}
        activePauses={activePauses}
        updatingId={updatingId}
        hasMore={hasMore}
        onOpenWorkDetail={onOpenWorkDetail}
        onOpenDiffReview={onOpenDiffReview}
        onOpenEmployeeDesk={onOpenEmployeeDesk}
        onTriageDecision={onTriageDecision}
        onRequestApprove={onRequestApprove}
        onLoadMore={onLoadMore}
      />
    );
  }
  if (view === "dag") {
    return (
      <WorkFlowGraph
        items={filteredItems}
        agents={agents}
        shifts={shifts}
        activePauses={activePauses}
        onOpenWork={onOpenWorkDetail}
      />
    );
  }
  return (
    <WorkBoardView
      columns={kanbanCols}
      agents={agents}
      allWork={allWork}
      shifts={shifts}
      activePauses={activePauses}
      onOpenWorkDetail={onOpenWorkDetail}
    />
  );
}

function ApproveWorkDialog({
  item,
  onClose,
  onConfirm,
}: {
  item: WorkItem | null;
  onClose: () => void;
  onConfirm: (item: WorkItem) => Promise<void>;
}) {
  if (!item) return null;
  const branch = extractWorkBranch(item);
  return (
    <ConsequenceConfirmDialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={branch ? `Merge & approve "${item.title}"?` : `Approve "${item.title}"?`}
      whatChanges={
        branch
          ? `Atomically merges ${branch} into main, marks work complete, and unblocks dependents.`
          : `Marks "${item.title}" complete and unblocks dependent items.`
      }
      whatStaysUntouched="Unrelated branches, financial books, and active employee cycles remain untouched."
      confirmLabel={branch ? "Merge & Approve" : "Approve"}
      tone="brand"
      onConfirm={() => onConfirm(item)}
    />
  );
}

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
    replaceRoute,
    openWorkDetail,
    openDiffReview,
    openEmployeeDesk,
    loadMoreWork,
    refreshAll,
    pushToast,
  } = useCompany();

  const view: WorkViewMode =
    activeRoute.kind === "missions" && activeRoute.view ? activeRoute.view : "list";
  const [query, setQuery] = useState("");
  const [ownerFilter, setOwnerFilter] = useState("all");
  const [healthFilter, setHealthFilter] = useState("all");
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
    return data.workItems.filter((item) => matchesWorkFilters(item, ownerFilter, healthFilter, q));
  }, [data.workItems, healthFilter, ownerFilter, query]);

  const filteredIds = useMemo(() => new Set(filteredItems.map((i) => i.work_id)), [filteredItems]);
  const groups = useMemo(
    () => buildWorkGroups(filteredItems, data.agents),
    [data.agents, filteredItems],
  );
  const kanbanCols = useMemo(
    () => buildKanbanColumns(filteredItems, data.agents),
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
        <Tabs
          label="Missions view mode"
          presentation="pill"
          value={view}
          onValueChange={(next) => {
            if (isWorkViewMode(next)) replaceRoute({ kind: "missions", view: next });
          }}
          items={[
            { id: "list", label: "List", count: filteredItems.length },
            { id: "board", label: "Board" },
            { id: "dag", label: "DAG" },
            { id: "routines", label: "Routines", count: data.timers.length },
          ]}
        />

        {view !== "routines" && (
          <div className="sd-toolbar-filters">
            <SearchField
              label="Filter missions"
              hiddenLabel
              size="compact"
              placeholder="Filter missions…"
              value={query}
              onValueChange={setQuery}
            />
            <Select
              label="Filter by owner"
              hiddenLabel
              size="compact"
              options={[
                { id: "all", label: "All owners" },
                ...activeAgents.map((a) => ({
                  id: a.agent_id,
                  label: agentDisplayName(a),
                })),
              ]}
              value={ownerFilter}
              onValueChange={setOwnerFilter}
            />
            <Select
              label="Filter by health"
              hiddenLabel
              size="compact"
              options={HEALTH_FILTER_OPTIONS}
              value={healthFilter}
              onValueChange={setHealthFilter}
            />
          </div>
        )}
      </div>

      <div className="sd-work-scroll">
        <WorkStageContent
          view={view}
          filteredItems={filteredItems}
          groups={groups}
          kanbanCols={kanbanCols}
          workById={workById}
          childrenMap={childrenMap}
          filteredIds={filteredIds}
          timers={data.timers}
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
      </div>

      <ApproveWorkDialog
        item={pendingApproveItem}
        onClose={() => setPendingApproveItem(null)}
        onConfirm={handleApproveConfirmed}
      />
    </>
  );
}
