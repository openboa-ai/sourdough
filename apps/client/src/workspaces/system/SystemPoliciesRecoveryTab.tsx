import { useState } from "react";
import { Badge, Button, Card, EmptyResult, Inline, List, ListRow, Stack } from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";
import { formatNsDateTime, humanActorName } from "../../state/format";

export function SystemPoliciesRecoveryTab() {
  const { client, data, refreshAll, pushToast } = useCompany();
  const [busyInboxId, setBusyInboxId] = useState<string | null>(null);

  const handleInboxOp = async (itemId: string, op: "retry" | "cancel") => {
    if (!client) return;
    setBusyInboxId(itemId);
    try {
      if (op === "retry") {
        await client.retryInbox(itemId);
        pushToast("Re-queued inbox item.");
      } else {
        await client.cancelInbox(itemId);
        pushToast("Cancelled inbox item.");
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update inbox item.");
    } finally {
      setBusyInboxId(null);
    }
  };

  return (
    <Stack gap={16}>
      <Card
        title="Governance Policies & Active Bindings"
        description="Effective grants and hard Permissions Boundaries enforced at the Control Plane gateway."
      >
        {data.policies.length === 0 ? (
          <EmptyResult empty="No dynamic policies configured yet." />
        ) : (
          <List label="Company policies" divided>
            {data.policies.map((p) => (
              <ListRow
                key={p.policy_id}
                title={`${p.name} (v${p.version})`}
                description={
                  (p.statements ?? [])
                    .map(
                      (s) =>
                        `${s.effect.toUpperCase()} ${s.action_pattern} (${s.resource_pattern})`,
                    )
                    .join(" · ") || p.description
                }
                trailing={
                  <Badge tone="neutral" dot={false}>
                    {(p.statements ?? []).length} rule(s)
                  </Badge>
                }
              />
            ))}
          </List>
        )}
      </Card>

      <Card
        title="Wake Queue & Dead-Letter Recovery"
        description="Inspect queued, in-flight, and dead-lettered autonomous triggers; retry or cancel safely."
      >
        {data.inboxItems.length === 0 ? (
          <EmptyResult empty="Wake queue is completely empty." />
        ) : (
          <List label="Inbox items" divided>
            {data.inboxItems.slice(0, 30).map((it) => (
              <ListRow
                key={it.item_id}
                title={`${humanActorName(it.agent_id, data.agents)} · ${it.topic}`}
                description={`Attempts: ${it.attempt_count}${it.last_error ? ` · Error: ${it.last_error}` : ""} · ${formatNsDateTime(it.updated_at_ns)}`}
                trailing={
                  <Badge
                    tone={
                      it.state === "dead_letter"
                        ? "danger"
                        : it.state === "running"
                          ? "brand"
                          : it.state === "done"
                            ? "success"
                            : "neutral"
                    }
                    dot={false}
                  >
                    {it.state.replace(/_/g, " ")}
                  </Badge>
                }
                actions={
                  it.state === "dead_letter" || it.state === "queued" ? (
                    <Inline gap={6}>
                      <Button
                        size="compact"
                        emphasis="soft"
                        pending={busyInboxId === it.item_id}
                        onClick={() => void handleInboxOp(it.item_id, "retry")}
                      >
                        Retry
                      </Button>
                      <Button
                        size="compact"
                        emphasis="quiet"
                        tone="danger"
                        pending={busyInboxId === it.item_id}
                        onClick={() => void handleInboxOp(it.item_id, "cancel")}
                      >
                        Cancel
                      </Button>
                    </Inline>
                  ) : undefined
                }
              />
            ))}
          </List>
        )}
      </Card>
    </Stack>
  );
}
