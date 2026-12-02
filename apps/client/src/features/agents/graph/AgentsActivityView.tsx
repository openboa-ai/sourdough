import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Badge,
  Button,
  Card,
  DataTable,
  EmptyResult,
  FilterBar,
  PageHeader,
  Result,
  RoutineRow,
  SegmentedControl,
  Skeleton,
  Stack,
  Text,
  List,
  type DataColumn,
  type DataRow,
} from "@openboa/yogurt";
import type { AgentsGraphProjection } from "../../../api/types";
import { useProjection } from "../../../api/useProjection";
import {
  formatFutureNsWithClock,
  formatNsWithClock,
} from "../../../lib/format";
import { useRouter } from "../../../state/store";
import { AgentGraphCanvas } from "./AgentGraphCanvas";
import { AgentListTable } from "./AgentListTable";
import { AgentTalksPanel } from "./AgentTalksPanel";
import {
  filterEdges,
  filterMatchingAgentIds,
  groupEdgesByPair,
  summarizeAgentStatuses,
  type StatusFilter,
} from "./layout";

const LIVE_TELEMETRY_REFRESH_MS = 1500;

export function AgentsActivityView() {
  const { navigate } = useRouter();
  const { data, loading, error, refetch } =
    useProjection<AgentsGraphProjection>("agents-graph");

  const [viewMode, setViewMode] = useState<"graph" | "list">(
    () => data?.default_view_mode ?? "list"
  );
  const initializedModeRef = useRef(Boolean(data));
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [prefersReducedMotion, setPrefersReducedMotion] = useState(
    () =>
      typeof window !== "undefined" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );

  useEffect(() => {
    if (data && !initializedModeRef.current) {
      setViewMode(data.default_view_mode);
      initializedModeRef.current = true;
    }
  }, [data]);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    const onChange = () => setPrefersReducedMotion(mq.matches);
    onChange();
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  const nodes = data?.nodes ?? [];
  const edges = data?.edges ?? [];
  const inboxItems = data?.inbox ?? [];
  const timers = data?.timers ?? [];
  const subscriptions = data?.subscriptions ?? [];
  const isCompanyPaused = data?.company_control?.operational_status === "paused";

  const hasActiveShift = useMemo(
    () =>
      nodes.some((n) => n.live_status === "working" || n.active_run !== null) ||
      inboxItems.some(
        (item) => item.state === "running" || item.state === "batched"
      ),
    [nodes, inboxItems]
  );

  useEffect(() => {
    if (!hasActiveShift) return;
    const timerId = window.setInterval(() => {
      refetch();
    }, LIVE_TELEMETRY_REFRESH_MS);
    return () => {
      window.clearInterval(timerId);
    };
  }, [hasActiveShift, refetch]);

  const nodeById = useMemo(
    () => new Map(nodes.map((n) => [n.agent_id, n])),
    [nodes]
  );

  const matchingAgentIds = useMemo(
    () => filterMatchingAgentIds(nodes, query, statusFilter),
    [nodes, query, statusFilter]
  );

  const filteredNodes = useMemo(
    () => nodes.filter((n) => matchingAgentIds.has(n.agent_id)),
    [nodes, matchingAgentIds]
  );

  const hasActiveFilter = query.trim().length > 0 || statusFilter !== "all";
  const pairGroups = useMemo(() => groupEdgesByPair(edges), [edges]);

  const filteredEdges = useMemo(
    () => filterEdges(edges, matchingAgentIds, query, statusFilter),
    [edges, matchingAgentIds, query, statusFilter]
  );

  const { workingCount, waitingCount, readyCount, blockedCount, archivedCount } =
    useMemo(() => summarizeAgentStatuses(nodes), [nodes]);

  const statusOptions = useMemo(() => {
    const opts: Array<{ id: StatusFilter; label: string }> = [
      { id: "all", label: `All (${nodes.length})` },
      { id: "working", label: `Working (${workingCount})` },
      { id: "waiting", label: `Waiting (${waitingCount})` },
      { id: "ready", label: `Ready (${readyCount})` },
    ];
    if (blockedCount > 0) {
      opts.push({ id: "blocked", label: `Blocked (${blockedCount})` });
    }
    if (archivedCount > 0) {
      opts.push({ id: "archived", label: `Archived (${archivedCount})` });
    }
    return opts;
  }, [nodes.length, workingCount, waitingCount, readyCount, blockedCount, archivedCount]);

  const openAgent = useCallback(
    (agentId: string) => {
      navigate(`/agents/${encodeURIComponent(agentId)}`, {
        focusReturnId: agentId,
      });
    },
    [navigate]
  );

  const clearFilter = useCallback(() => {
    setQuery("");
    setStatusFilter("all");
  }, []);

  const inboxCols: DataColumn[] = [
    { id: "agent", label: "Agent", kind: "identity" },
    { id: "topic", label: "Event Topic", kind: "role" },
    { id: "tier", label: "Priority", kind: "numeric", align: "end" },
    { id: "state", label: "State", kind: "role" },
    { id: "resource", label: "Resource", kind: "text" },
    { id: "updated", label: "Updated", kind: "numeric", align: "end" },
  ];

  const inboxRows: DataRow[] = inboxItems.map((q) => {
    const owner = nodeById.get(q.agent_id);
    return {
      id: q.item_id,
      cells: {
        agent: owner ? owner.display_name : q.agent_id,
        topic: (
          <Badge tone="neutral" variant="soft" dot={false}>
            {q.topic}
          </Badge>
        ),
        tier: <Text className="sd-tabular">P{q.priority_tier}</Text>,
        state: (
          <Badge
            tone={
              q.state === "running" || q.state === "batched"
                ? "brand"
                : q.state === "waiting"
                  ? "warning"
                  : "neutral"
            }
            variant="soft"
            dot={false}
          >
            {q.state}
          </Badge>
        ),
        resource: <Text className="sd-mono">{q.resource_ref || "company"}</Text>,
        updated: (
          <Text className="sd-tabular">
            {formatNsWithClock(q.updated_at_ns, "Unavailable")}
          </Text>
        ),
      },
    };
  });

  if (loading && !data) {
    return (
      <Stack gap={16}>
        <PageHeader
          title="Agents & Activity"
          detail="Loading live team roster, agent inboxes, timers, and subscriptions..."
        />
        <Skeleton label="Loading agents" lines={5} />
      </Stack>
    );
  }

  if (!data) {
    return (
      <Result
        title="Agents & Activity unavailable"
        action={
          <Button emphasis="soft" shape="pill" onClick={refetch}>
            Retry
          </Button>
        }
      >
        {error ?? "Could not load agent graph."}
      </Result>
    );
  }

  return (
    <Stack gap={12}>
      <PageHeader
        title="Agents"
        detail={`${data.nodes.length} ${data.nodes.length === 1 ? "agent" : "agents"} · ${inboxItems.length} Inbox item(s) · ${timers.length} Timer(s) · ${subscriptions.length} Subscription(s) · Read-only visibility`}
        action={
          <div className="sd-intrinsic">
            <SegmentedControl
              label="Agents view mode"
              value={viewMode}
              onValueChange={(next) => setViewMode(next as "graph" | "list")}
              options={[
                { id: "graph", label: "Graph" },
                { id: "list", label: "List" },
              ]}
            />
          </div>
        }
      />

      <FilterBar
        label="Filter agents"
        hiddenLabel
        placeholder="Filter agents by name, role, or current task..."
        size="compact"
        query={query}
        onQueryChange={setQuery}
      >
        <div className="sd-intrinsic">
          <SegmentedControl
            label="Filter agents by live status"
            value={statusFilter}
            onValueChange={(next) => setStatusFilter(next as StatusFilter)}
            options={statusOptions}
          />
        </div>
      </FilterBar>

      {viewMode === "graph" ? (
        filteredNodes.length === 0 ? (
          <Card variant="raised">
            <EmptyResult query={query || statusFilter} onClear={clearFilter} />
          </Card>
        ) : (
          <AgentGraphCanvas
            companyId={data.company_id}
            nodes={data.nodes}
            edges={data.edges}
            pairGroups={pairGroups}
            nodeById={nodeById}
            matchingAgentIds={matchingAgentIds}
            hasActiveFilter={hasActiveFilter}
            prefersReducedMotion={prefersReducedMotion}
            onOpenAgent={openAgent}
          />
        )
      ) : (
        <AgentListTable
          filteredNodes={filteredNodes}
          nodeById={nodeById}
          query={query}
          statusFilter={statusFilter}
          prefersReducedMotion={prefersReducedMotion}
          onOpenAgent={openAgent}
          onClearFilter={clearFilter}
        />
      )}

      <div className="sd-split-equal">
        <Card
          title={`Agent Inboxes (${inboxItems.length})`}
          description="Read-only single Actor Mailbox across all active Agents (running, batched, queued, waiting)"
          variant="raised"
          density="compact"
          className="sd-ledger-card"
        >
          {inboxRows.length === 0 ? (
            <Text variant="help">All Agent Inboxes are currently empty.</Text>
          ) : (
            <DataTable caption="Active agent inboxes" columns={inboxCols} rows={inboxRows} />
          )}
        </Card>

        <Card
          title={`Timers (${timers.length}) & Subscriptions (${subscriptions.length})`}
          description="Read-only follow-up/schedule Timers and stateless Event Bus broadcast filters"
          variant="raised"
          density="compact"
        >
          {timers.length === 0 && subscriptions.length === 0 ? (
            <Text variant="help">No active Timers or Subscriptions registered.</Text>
          ) : (
            <List label="Company timers and subscriptions" divided>
              {timers.map((t) => {
                const owner = nodeById.get(t.owner_id);
                const ownerLabel = owner ? owner.display_name : t.owner_id;
                const isSchedule = t.timer_kind === "schedule" && typeof t.interval_ns === "number";
                const cadenceDetail = isSchedule
                  ? `every ${Math.round((t.interval_ns ?? 0) / 1_000_000_000)}s`
                  : "one-shot follow-up";
                return (
                  <li key={t.timer_id} className="yg-list-item">
                    <RoutineRow
                      routine={{
                        id: t.timer_id,
                        title: `${t.timer_kind === "follow_up" ? "Follow-up" : "Schedule"} · ${t.label}`,
                        cadence: `${ownerLabel} · ${cadenceDetail} · Fires: ${t.fire_count}`,
                        state: isCompanyPaused
                          ? "paused"
                          : t.status === "active"
                            ? "scheduled"
                            : "paused",
                        nextRun: formatFutureNsWithClock(t.due_at_ns, "Pending"),
                      }}
                    />
                  </li>
                );
              })}
              {subscriptions.map((s) => {
                const owner = nodeById.get(s.agent_id);
                const ownerLabel = owner ? owner.display_name : s.agent_id;
                return (
                  <li key={s.subscription_id} className="yg-list-item">
                    <RoutineRow
                      routine={{
                        id: s.subscription_id,
                        title: `Sub · ${s.label}`,
                        cadence: `${ownerLabel} · topic:${s.topic_pattern}${s.resource_filter ? ` · res:${s.resource_filter}` : ""}`,
                        state: isCompanyPaused
                          ? "paused"
                          : s.enabled === 1
                            ? "scheduled"
                            : "paused",
                        nextRun: "Event Bus",
                      }}
                    />
                  </li>
                );
              })}
            </List>
          )}
        </Card>
      </div>

      <AgentTalksPanel
        totalEdgeCount={data.edges.length}
        filteredEdges={filteredEdges}
        nodeById={nodeById}
      />
    </Stack>
  );
}
