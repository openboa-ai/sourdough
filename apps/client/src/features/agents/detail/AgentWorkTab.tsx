import { Fragment } from "react";
import {
  Badge,
  Card,
  DataTable,
  DisclosureRow,
  Divider,
  List,
  RoutineRow,
  Stack,
  Surface,
  Text,
  WorkEvent,
  type DataColumn,
  type DataRow,
} from "@openboa/yogurt";
import type {
  AgentDetailProjection,
  AgentQueueEnvelopeItem,
  ArmedTriggerItem,
} from "../../../api/types";
import {
  formatFutureNsWithClock,
  formatNsWithClock,
} from "../../../lib/format";
import {
  workEventKindForRun,
  workEventStateForRun,
  workItemStateTone,
} from "./helpers";

export interface AgentWorkTabProps {
  agentId: string;
  workItems: AgentDetailProjection["tabs"]["work_items"];
  workActivity: AgentDetailProjection["tabs"]["work_activity"];
  conditions: AgentDetailProjection["tabs"]["conditions"];
  armedTriggers?: ArmedTriggerItem[];
  agentQueue?: AgentQueueEnvelopeItem[];
}

export function AgentWorkTab({
  agentId,
  workItems,
  workActivity,
  conditions,
  armedTriggers,
  agentQueue,
}: AgentWorkTabProps) {
  void agentId;
  const queueItems = agentQueue ?? [];

  const queueCols: DataColumn[] = [
    { id: "source", label: "Wake Source", kind: "identity" },
    { id: "priority", label: "Tier", kind: "numeric", align: "end" },
    { id: "state", label: "State", kind: "role" },
    { id: "attempts", label: "Attempts", kind: "numeric", align: "end" },
    { id: "resource", label: "Resource", kind: "text" },
    { id: "updated", label: "Updated", kind: "numeric", align: "end" },
  ];

  const queueRows: DataRow[] =
    queueItems.length > 0
      ? queueItems.map((item) => ({
          id: item.envelope_id,
          cells: {
            source: (
              <Stack gap={2}>
                <Text variant="body">{item.source_kind}</Text>
                <Text variant="meta" className="sd-mono">
                  {item.envelope_id}
                </Text>
              </Stack>
            ),
            priority: <Text className="sd-tabular">P{item.priority_tier}</Text>,
            state: (
              <Badge
                tone={workItemStateTone(item.state)}
                variant="soft"
                dot={false}
              >
                {item.state}
              </Badge>
            ),
            attempts: <Text className="sd-tabular">{item.attempt_count}</Text>,
            resource: <Text className="sd-mono">{item.resource_ref || "company"}</Text>,
            updated: (
              <Text className="sd-tabular">
                {formatNsWithClock(item.updated_at_ns, "Unavailable")}
              </Text>
            ),
          },
        }))
      : workItems.map((item) => ({
          id: item.work_item_id,
          cells: {
            source: (
              <Stack gap={2}>
                <Text variant="body">{item.duty_kind}</Text>
                <Text variant="meta" className="sd-mono">
                  {item.work_item_id}
                </Text>
              </Stack>
            ),
            priority: <Text className="sd-tabular">—</Text>,
            state: (
              <Badge
                tone={workItemStateTone(item.state)}
                variant="soft"
                dot={false}
              >
                {item.state}
              </Badge>
            ),
            attempts: <Text className="sd-tabular">{item.attempt_count ?? 0}</Text>,
            resource: <Text className="sd-mono">{item.source_id}</Text>,
            updated: (
              <Text className="sd-tabular">
                {formatNsWithClock(item.updated_at_ns, "Unavailable")}
              </Text>
            ),
          },
        }));

  return (
    <Stack gap={12}>
      <Card
        title={`Agent Queue (${queueRows.length})`}
        description="Read-only unified wake queue for this Agent (whole-company Pause/Resume controls execution)"
        variant="raised"
        className="sd-ledger-card"
      >
        {queueRows.length === 0 ? (
          <Text variant="help">No envelopes recorded in this Agent's queue.</Text>
        ) : (
          <DataTable caption="Agent wake queue" columns={queueCols} rows={queueRows} />
        )}
      </Card>

      <Card
        title={`Armed Triggers (${armedTriggers ? armedTriggers.length : conditions.length})`}
        description="Read-only Agent-configured timer schedules and event-bus subscriptions"
        variant="raised"
      >
        {armedTriggers && armedTriggers.length > 0 ? (
          <List label="Agent armed triggers" divided>
            {armedTriggers.map((t) => {
              const parts = [
                t.trigger_id,
                t.trigger_kind === "event"
                  ? `topic:${t.topic_pattern ?? "*"}`
                  : `every ${Math.round((t.interval_ns ?? 0) / 1_000_000_000)}s`,
                `${t.misfire_policy} / ${t.overlap_policy}`,
                `Fires: ${t.fire_count}`,
              ];
              return (
                <li key={t.trigger_id} className="yg-list-item">
                  <RoutineRow
                    routine={{
                      id: t.trigger_id,
                      title: t.label,
                      cadence: parts.join(" · "),
                      state: t.enabled === 1 ? "scheduled" : "paused",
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
        ) : conditions.length === 0 ? (
          <Text variant="help">No triggers armed for this Agent.</Text>
        ) : (
          <List label="Agent wake conditions" divided>
            {conditions.map((c) => (
              <li key={c.condition_id} className="yg-list-item">
                <RoutineRow
                  routine={{
                    id: c.condition_id,
                    title: c.source_identity || c.trigger_kind,
                    cadence: `${c.trigger_kind} · ${c.condition_id} · Fires: ${c.fire_count ?? 0}`,
                    state: c.status === "armed" ? "scheduled" : "paused",
                    nextRun:
                      c.due_at_ns === null
                        ? "Event-driven"
                        : formatFutureNsWithClock(c.due_at_ns, "Not scheduled"),
                  }}
                />
              </li>
            ))}
          </List>
        )}
      </Card>

      <Card title="Recent Shift Activity" variant="raised">
        {workActivity.length === 0 ? (
          <Text variant="help">No shifts executed for this Agent yet.</Text>
        ) : (
          <Stack gap={12}>
            {workActivity.map((run, idx) => (
              <Fragment key={run.run_id}>
                {idx > 0 ? <Divider /> : null}
                <Stack gap={6}>
                  <WorkEvent
                    event={{
                      id: run.run_id,
                      kind: workEventKindForRun(run.status),
                      title: run.duty_kind,
                      detail: `Envelope ${run.work_item_id} · Fence #${run.fencing_token} · Created ${formatNsWithClock(run.created_at_ns, "Unavailable")}`,
                      time: formatNsWithClock(run.updated_at_ns, "Unavailable"),
                      state: workEventStateForRun(run.status),
                    }}
                  />
                  {run.outcome !== null ? (
                    <DisclosureRow label="Shift details" initiallyOpen={false}>
                      <Surface variant="surface" density="compact">
                        <Text as="p" className="sd-mono sd-agent-pre">
                          {JSON.stringify(run.outcome, null, 2)}
                        </Text>
                      </Surface>
                    </DisclosureRow>
                  ) : null}
                </Stack>
              </Fragment>
            ))}
          </Stack>
        )}
      </Card>
    </Stack>
  );
}
