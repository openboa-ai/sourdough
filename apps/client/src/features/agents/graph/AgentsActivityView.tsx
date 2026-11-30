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
  const agentQueues = data?.agent_queues ?? [];
  const armedTriggers = data?.armed_triggers ?? [];
  const isCompanyPaused = data?.company_control?.operational_status === "paused";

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

  const queueCols: DataColumn[] = [
    { id: "agent", label: "Agent", kind: "identity" },
    { id: "source", label: "Wake Source", kind: "role" },
    { id: "tier", label: "Priority", kind: "numeric", align: "end" },
    { id: "state", label: "State", kind: "role" },
    { id: "resource", label: "Resource", kind: "text" },
    { id: "updated", label: "Updated", kind: "numeric", align: "end" },
  ];

  const queueRows: DataRow[] = agentQueues.map((q) => {
    const owner = nodeById.get(q.agent_id);
    return {
      id: q.envelope_id,
      cells: {
        agent: owner ? owner.display_name : q.agent_id,
        source: (
          <Badge tone="neutral" variant="soft" dot={false}>
            {q.source_kind}
          </Badge>
        ),
        tier: <Text className="sd-tabular">P{q.priority_tier}</Text>,
        state: (
          <Badge
            tone={
              q.state === "running"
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
          detail="Loading live team roster, queues, and armed triggers..."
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
        detail={`${data.nodes.length} ${data.nodes.length === 1 ? "agent" : "agents"} · ${agentQueues.length} active queue item(s) · ${armedTriggers.length} armed trigger(s) · Read-only visibility (use topbar Pause/Resume for whole-company control)`}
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
          title={`Agent Queues (${agentQueues.length})`}
          description="Read-only unified wake queue across all active Agents (running, queued, waiting)"
          variant="raised"
          density="compact"
          className="sd-ledger-card"
        >
          {queueRows.length === 0 ? (
            <Text variant="help">All Agent queues are currently empty.</Text>
          ) : (
            <DataTable caption="Active agent queues" columns={queueCols} rows={queueRows} />
          )}
        </Card>

        <Card
          title={`Armed Triggers (${armedTriggers.length})`}
          description="Read-only Agent-managed timers and event-bus subscriptions"
          variant="raised"
          density="compact"
        >
          {armedTriggers.length === 0 ? (
            <Text variant="help">No triggers armed across active Agents.</Text>
          ) : (
            <List label="Armed company triggers" divided>
              {armedTriggers.map((t) => {
                const owner = nodeById.get(t.target_agent_id);
                const ownerLabel = owner ? owner.display_name : t.target_agent_id;
                const detailParts = [
                  ownerLabel,
                  t.trigger_kind === "event"
                    ? `topic:${t.topic_pattern ?? "*"}`
                    : `timer:${Math.round((t.interval_ns ?? 0) / 1_000_000_000)}s`,
                  `${t.misfire_policy}/${t.overlap_policy}`,
                  `Fires: ${t.fire_count}`,
                ];
                return (
                  <li key={t.trigger_id} className="yg-list-item">
                    <RoutineRow
                      routine={{
                        id: t.trigger_id,
                        title: t.label,
                        cadence: detailParts.join(" · "),
                        state: isCompanyPaused
                          ? "paused"
                          : t.enabled === 1
                            ? "scheduled"
                            : "paused",
                        nextRun:
                          t.trigger_kind === "timer" && t.next_fire_at_ns
                            ? formatFutureNsWithClock(t.next_fire_at_ns, "Pending")
                            : "Event-driven",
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
