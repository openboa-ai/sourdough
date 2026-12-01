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
  InboxItemSummary,
  SubscriptionItem,
  TimerItem,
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
  inboxItems: InboxItemSummary[];
  timers: TimerItem[];
  subscriptions: SubscriptionItem[];
}

export function AgentWorkTab({
  agentId,
  inboxItems,
  timers,
  subscriptions,
}: AgentWorkTabProps) {
  void agentId;

  const inboxCols: DataColumn[] = [
    { id: "topic", label: "Event Topic", kind: "identity" },
    { id: "priority", label: "Tier", kind: "numeric", align: "end" },
    { id: "state", label: "State", kind: "role" },
    { id: "attempts", label: "Attempts", kind: "numeric", align: "end" },
    { id: "resource", label: "Resource", kind: "text" },
    { id: "updated", label: "Updated", kind: "numeric", align: "end" },
  ];

  const inboxRows: DataRow[] = inboxItems.map((item) => ({
    id: item.item_id,
    cells: {
      topic: (
        <Stack gap={2}>
          <Text variant="body">{item.topic}</Text>
          <Text variant="meta" className="sd-mono">
            {item.item_id} · {item.event_id}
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
  }));

  return (
    <Stack gap={12}>
      <Card
        title={`Agent Inbox (${inboxRows.length})`}
        description="Read-only single Actor Mailbox for this Agent (whole-company Pause/Resume controls execution)"
        variant="raised"
        className="sd-ledger-card"
      >
        {inboxRows.length === 0 ? (
          <Text variant="help">No Events recorded in this Agent's Inbox.</Text>
        ) : (
          <DataTable caption="Agent inbox" columns={inboxCols} rows={inboxRows} />
        )}
      </Card>

      <div className="sd-split-equal">
        <Card
          title={`Timers (${timers.length})`}
          description="Read-only follow-up and recurring schedule Timers emitting timer:due Events"
          variant="raised"
        >
          {timers.length === 0 ? (
            <Text variant="help">No Timers configured for this Agent.</Text>
          ) : (
            <List label="Agent timers" divided>
              {timers.map((t) => {
                const isSchedule =
                  t.timer_kind === "schedule" && typeof t.interval_ns === "number";
                const cadenceText = isSchedule
                  ? `every ${Math.round((t.interval_ns ?? 0) / 1_000_000_000)}s`
                  : "one-shot follow-up";
                return (
                  <li key={t.timer_id} className="yg-list-item">
                    <RoutineRow
                      routine={{
                        id: t.timer_id,
                        title: `${t.timer_kind === "follow_up" ? "Follow-up" : "Schedule"} · ${t.label}`,
                        cadence: `${t.timer_id} · ${cadenceText} · ${t.status} · Fires: ${t.fire_count}`,
                        state: t.status === "active" ? "scheduled" : "paused",
                        nextRun:
                          t.status === "active"
                            ? formatFutureNsWithClock(t.due_at_ns, "Pending")
                            : t.status,
                      }}
                    />
                  </li>
                );
              })}
            </List>
          )}
        </Card>

        <Card
          title={`Subscriptions (${subscriptions.length})`}
          description="Read-only stateless Event Bus broadcast filters (direct @mentions & DMs route automatically)"
          variant="raised"
        >
          {subscriptions.length === 0 ? (
            <Text variant="help">No broadcast Subscriptions registered for this Agent.</Text>
          ) : (
            <List label="Agent subscriptions" divided>
              {subscriptions.map((s) => (
                <li key={s.subscription_id} className="yg-list-item">
                  <RoutineRow
                    routine={{
                      id: s.subscription_id,
                      title: s.label,
                      cadence: `${s.subscription_id} · topic:${s.topic_pattern}${s.resource_filter ? ` · res:${s.resource_filter}` : ""}`,
                      state: s.enabled === 1 ? "scheduled" : "paused",
                      nextRun: "Event Bus",
                    }}
                  />
                </li>
              ))}
            </List>
          )}
        </Card>
      </div>

      <Card title="Recent Shift Activity" variant="raised">
        {inboxItems.length === 0 ? (
          <Text variant="help">No shifts executed for this Agent yet.</Text>
        ) : (
          <Stack gap={12}>
            {inboxItems.map((item, idx) => (
              <Fragment key={item.item_id}>
                {idx > 0 ? <Divider /> : null}
                <Stack gap={6}>
                  <WorkEvent
                    event={{
                      id: item.run_id || item.item_id,
                      kind: workEventKindForRun(item.state),
                      title: item.topic,
                      detail: `Item ${item.item_id} · Event ${item.event_id} · Fence #${item.fencing_token ?? 0} · Created ${formatNsWithClock(item.created_at_ns, "Unavailable")}`,
                      time: formatNsWithClock(item.updated_at_ns, "Unavailable"),
                      state: workEventStateForRun(item.state),
                    }}
                  />
                  {item.last_error ? (
                    <DisclosureRow label="Shift error details" initiallyOpen={false}>
                      <Surface variant="surface" density="compact">
                        <Text as="p" className="sd-mono sd-agent-pre">
                          {item.last_error}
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
