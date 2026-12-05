import { useEffect, useMemo, useState } from "react";
import {
  Badge,
  Button,
  Card,
  CodeBlock,
  EmptyResult,
  Inline,
  List,
  ListRow,
  RecordFacts,
  Select,
  Stack,
  Text,
} from "@openboa/yogurt";
import type { RepoFileContent } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  formatMinorAmount,
  formatNsDateTime,
  formatTokenCount,
} from "../../state/format";
import { ConsequenceConfirmDialog } from "../ConsequenceConfirmDialog";
import { MarkdownView } from "../MarkdownView";

export function CharterAuthorityFullscreen({ initialAgentId }: { initialAgentId?: string }) {
  const { client, data, openDirectCeo, refreshAll, pushToast } = useCompany();
  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const [selectedAgentId, setSelectedAgentId] = useState<string>(
    initialAgentId ?? activeAgents[0]?.agent_id ?? "ceo",
  );
  const [charter, setCharter] = useState<RepoFileContent | null>(null);
  const [charterRaw, setCharterRaw] = useState(false);
  const [confirmAction, setConfirmAction] = useState<"pause" | "retire" | null>(null);
  const [busyInboxId, setBusyInboxId] = useState<string | null>(null);

  useEffect(() => {
    if (!client) return;
    let cancelled = false;
    void client
      .readRepoFile("CHARTER.md", "main")
      .then((res) => {
        if (!cancelled) setCharter(res);
      })
      .catch(() => {
        if (!cancelled) setCharter(null);
      });
    return () => {
      cancelled = true;
    };
  }, [client]);

  const agent = data.agents.find((a) => a.agent_id === selectedAgentId) ?? activeAgents[0] ?? null;
  const agentSubject = agent ? `agent:${agent.agent_id}` : "";
  const agentBindings = useMemo(
    () => data.policyBindings.filter((b) => b.subject_id === agentSubject),
    [data.policyBindings, agentSubject],
  );
  const agentInbox = useMemo(
    () => (agent ? data.inboxItems.filter((i) => i.agent_id === agent.agent_id) : []),
    [data.inboxItems, agent],
  );
  const agentPaused = Boolean(
    agent && (data.status?.active_pauses ?? []).includes(`agent:${agent.agent_id}`),
  );

  // REQ-FIN-04 compliant post-hoc observed AI spend share (zero unenforced budget caps)
  const spendStats = useMemo(() => {
    const totalMinor = data.usageRecords.reduce(
      (s, u) => s + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
      0,
    );
    const mine = agent
      ? data.usageRecords.filter((u) => u.agent_id === agent.agent_id)
      : [];
    const myMinor = mine.reduce(
      (s, u) => s + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
      0,
    );
    const myTokens = mine.reduce((s, u) => s + u.input_tokens + u.output_tokens, 0);
    const pct = totalMinor > 0 ? Math.round((myMinor / totalMinor) * 100) : 0;
    return { myMinor, myTokens, pct };
  }, [data.usageRecords, agent]);

  const handleInboxOp = async (itemId: string, op: "retry" | "cancel") => {
    if (!client) return;
    setBusyInboxId(itemId);
    try {
      if (op === "retry") {
        await client.retryInbox(itemId);
        pushToast("Re-queued inbox item for immediate retry.");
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

  const handleConfirmedGovernance = async () => {
    if (!client || !agent || !confirmAction) return;
    try {
      if (confirmAction === "pause") {
        if (agentPaused) {
          await client.resumePause(`agent:${agent.agent_id}`);
          pushToast(`Resumed ${agentDisplayName(agent)}.`);
        } else {
          await client.engagePause(`agent:${agent.agent_id}`, "Board scoped pause");
          pushToast(`Paused ${agentDisplayName(agent)}.`);
        }
      } else {
        await client.callAction("agent.update", {
          agent_id: agent.agent_id,
          mode: "retire",
          reason: "Retired by Board governance action",
        });
        pushToast(`Retired ${agentDisplayName(agent)}.`);
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Governance action failed.");
    } finally {
      setConfirmAction(null);
    }
  };

  return (
    <Stack gap={24}>
      <Card
        title="Company Charter"
        description="Governing purpose, risk guardrails, and operating boundaries published in /repo/CHARTER.md."
        headerAction={
          <Inline gap={8}>
            <Button size="compact" emphasis="quiet" onClick={() => setCharterRaw((v) => !v)}>
              {charterRaw ? "Rendered" : "Raw"}
            </Button>
            <Button
              size="compact"
              emphasis="filled"
              tone="brand"
              onClick={() =>
                openDirectCeo({
                  contextLabel: "Charter Amendment Proposal",
                  initialText:
                    "Draft a proposed amendment to /repo/CHARTER.md on a work/* branch for Board review:",
                  createGoal: true,
                })
              }
            >
              Propose Charter Amendment (via CEO)
            </Button>
          </Inline>
        }
      >
        {charter ? (
          charterRaw ? (
            <CodeBlock code={charter.content} language="markdown" />
          ) : (
            <MarkdownView content={charter.content} />
          )
        ) : (
          <EmptyResult empty="CHARTER.md has not been published yet." />
        )}
      </Card>

      <Card
        title="Employee Authority & Permissions Boundaries"
        description="Inspect effective grants, hard permission boundaries, observed AI spend share, and inbox recovery."
        headerAction={
          data.agents.length > 0 ? (
            <Select
              label="Employee"
              value={selectedAgentId}
              onValueChange={setSelectedAgentId}
              options={data.agents.map((a) => ({
                id: a.agent_id,
                label: `${agentDisplayName(a)}${a.role ? ` · ${a.role}` : ""}${a.status === "retired" ? " (Retired)" : ""}`,
              }))}
            />
          ) : undefined
        }
      >
        {agent ? (
          <Stack gap={16}>
            <RecordFacts
              source={`${agentDisplayName(agent)}${agent.role ? ` · ${agent.role}` : ""} (${agent.status})`}
              asOf="Observed telemetry (post-hoc)"
              facts={[
                {
                  id: "spend",
                  label: "Observed AI Spend",
                  value: formatMinorAmount(spendStats.myMinor, "USD", 6),
                },
                { id: "share", label: "Company Spend Share", value: `${spendStats.pct}%` },
                {
                  id: "tokens",
                  label: "Observed Tokens",
                  value: formatTokenCount(spendStats.myTokens),
                },
                {
                  id: "bindings",
                  label: "Active Policy Bindings",
                  value: String(agentBindings.length),
                },
              ]}
            />

            <Stack gap={8}>
              <Text variant="cap">Effective Grants &amp; Permissions Boundaries</Text>
              {agentBindings.length === 0 ? (
                <EmptyResult empty="No explicit policy bindings attached to this employee." />
              ) : (
                <List label="Employee policy bindings" divided>
                  {agentBindings.map((b) => (
                    <ListRow
                      key={b.binding_id}
                      title={b.policy_name || b.policy_id}
                      description={
                        b.statements
                          .map(
                            (s) =>
                              `${s.effect.toUpperCase()} ${s.action_pattern} on ${s.resource_pattern}`,
                          )
                          .join(" · ") || `Scope ${b.resource_scope}`
                      }
                      trailing={
                        <Badge
                          tone={b.binding_kind === "boundary" ? "warning" : "brand"}
                          dot={false}
                        >
                          {b.binding_kind === "boundary" ? "Permissions Boundary" : "Grant"}
                        </Badge>
                      }
                    />
                  ))}
                </List>
              )}
            </Stack>

            <Stack gap={8}>
              <Text variant="cap">Pending &amp; Failed Wake Queue ({agentInbox.length})</Text>
              {agentInbox.length === 0 ? (
                <Text variant="help">Inbox queue is clear for {agentDisplayName(agent)}.</Text>
              ) : (
                <List label="Employee inbox items" divided>
                  {agentInbox.slice(0, 10).map((it) => (
                    <ListRow
                      key={it.item_id}
                      title={`${it.topic} (${it.state.replace(/_/g, " ")})`}
                      description={
                        it.last_error
                          ? `Attempt ${it.attempt_count} · Error: ${it.last_error}`
                          : `Attempt ${it.attempt_count} · Created ${formatNsDateTime(it.created_at_ns)}`
                      }
                      trailing={
                        <Badge
                          tone={
                            it.state === "dead_letter"
                              ? "danger"
                              : it.state === "running"
                                ? "brand"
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
            </Stack>

            {agent.status === "active" && (
              <Inline justify="end" gap={8}>
                <Button
                  size="compact"
                  emphasis="soft"
                  tone={agentPaused ? "brand" : "danger"}
                  onClick={() => setConfirmAction("pause")}
                >
                  {agentPaused ? `Resume ${agentDisplayName(agent)}` : `Pause ${agentDisplayName(agent)}`}
                </Button>
                {agent.agent_id !== "ceo" && (
                  <Button
                    size="compact"
                    emphasis="quiet"
                    tone="danger"
                    onClick={() => setConfirmAction("retire")}
                  >
                    Retire employee
                  </Button>
                )}
              </Inline>
            )}
          </Stack>
        ) : (
          <EmptyResult empty="No employees registered." />
        )}
      </Card>

      <ConsequenceConfirmDialog
        open={confirmAction !== null && agent !== null}
        onOpenChange={(open) => {
          if (!open) setConfirmAction(null);
        }}
        title={
          confirmAction === "retire"
            ? `Retire ${agent ? agentDisplayName(agent) : "employee"}?`
            : agentPaused
              ? `Resume ${agent ? agentDisplayName(agent) : "employee"}?`
              : `Pause ${agent ? agentDisplayName(agent) : "employee"}?`
        }
        whatChanges={
          confirmAction === "retire"
            ? "Revokes active tokens, halts future autonomous runs, and moves this employee to the retired custody ledger."
            : agentPaused
              ? "Restores autonomous scheduling and queued work for this employee."
              : "Halts this employee's active tokens and future runs without pausing the rest of the company."
        }
        whatStaysUntouched="Published /repo files, historical shifts, audit records, and other employees remain intact."
        confirmLabel={
          confirmAction === "retire"
            ? "Retire employee"
            : agentPaused
              ? "Resume employee"
              : "Pause employee"
        }
        tone={confirmAction === "pause" && agentPaused ? "brand" : "danger"}
        onConfirm={handleConfirmedGovernance}
      />
    </Stack>
  );
}
