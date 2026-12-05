import { useEffect, useMemo, useState } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  CodeBlock,
  DisclosureRow,
  EmptyResult,
  Inline,
  List,
  ListRow,
  Notice,
  RecordFacts,
  SegmentedControl,
  Sheet,
  Stack,
  Surface,
  Tabs,
  Text,
  Textarea,
} from "@openboa/yogurt";
import type { RepoFileContent } from "../api/types";
import { useCompany } from "../state/companyStore";
import {
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
  formatMinorAmount,
  formatNsDateTime,
  formatTokenCount,
  humanCron,
  humanShiftStatus,
  humanWorkStatus,
} from "../state/format";
import { MarkdownView } from "./MarkdownView";

export function EmployeeDeskSheet() {
  const {
    client,
    data,
    inspectedAgentId,
    closeEmployeeDesk,
    openDirectCeo,
    openShiftTrace,
    openCharterAuthority,
    openRepoFile,
    refreshAll,
    pushToast,
  } = useCompany();

  const [tab, setTab] = useState("overview");
  const [selectedFile, setSelectedFile] = useState<RepoFileContent | null>(null);
  const [rawMarkdown, setRawMarkdown] = useState(false);
  const [loadingFile, setLoadingFile] = useState(false);

  const [steerMode, setSteerMode] = useState<"follow_up" | "interrupt_redirect">("follow_up");
  const [steerMsg, setSteerMsg] = useState("");
  const [steering, setSteering] = useState(false);

  const agent = useMemo(
    () => data.agents.find((a) => a.agent_id === inspectedAgentId) ?? null,
    [data.agents, inspectedAgentId],
  );
  const isCeo = agent?.agent_id === "ceo";

  const agentShifts = useMemo(
    () => (agent ? data.shifts.filter((s) => s.agent_id === agent.agent_id) : []),
    [data.shifts, agent],
  );
  const agentWork = useMemo(
    () => (agent ? data.workItems.filter((w) => w.assignee_id === agent.agent_id) : []),
    [data.workItems, agent],
  );
  const agentTimers = useMemo(
    () => (agent ? data.timers.filter((t) => t.agent_id === agent.agent_id) : []),
    [data.timers, agent],
  );
  const agentBindings = useMemo(
    () =>
      agent ? data.policyBindings.filter((b) => b.subject_id === `agent:${agent.agent_id}`) : [],
    [data.policyBindings, agent],
  );
  const agentFiles = useMemo(() => {
    if (!agent) return [];
    const prefix = `agents/${agent.agent_id}/`;
    return data.repoFiles.filter((f) => f.kind === "file" && f.path.startsWith(prefix));
  }, [data.repoFiles, agent]);

  const observedSpend = useMemo(() => {
    if (!agent) return { minor: 0, tokens: 0, pct: 0 };
    const totalMinor = data.usageRecords.reduce(
      (s, u) => s + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
      0,
    );
    const mine = data.usageRecords.filter((u) => u.agent_id === agent.agent_id);
    const minor = mine.reduce(
      (s, u) => s + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
      0,
    );
    const tokens = mine.reduce((s, u) => s + u.input_tokens + u.output_tokens, 0);
    return { minor, tokens, pct: totalMinor > 0 ? Math.round((minor / totalMinor) * 100) : 0 };
  }, [data.usageRecords, agent]);

  useEffect(() => {
    setTab("overview");
    setSelectedFile(null);
    setRawMarkdown(false);
    setSteerMsg("");
    setSteerMode("follow_up");
  }, [inspectedAgentId]);

  const handleOpenFile = async (path: string) => {
    if (!client) return;
    setLoadingFile(true);
    try {
      const content = await client.readRepoFile(path, "main");
      setSelectedFile(content);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not open file.");
    } finally {
      setLoadingFile(false);
    }
  };

  const handleSteer = async () => {
    if (!client || !agent || !steerMsg.trim()) return;
    setSteering(true);
    try {
      const res = await client.steerAgent(agent.agent_id, steerMode, steerMsg.trim());
      setSteerMsg("");
      pushToast(
        res.paused
          ? `Queued override for ${agentDisplayName(agent)} (paused — will run on resume).`
          : res.interrupted_shift_id
            ? `Interrupted active run and redirected ${agentDisplayName(agent)}.`
            : `Queued priority follow-up for ${agentDisplayName(agent)}.`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not direct employee.");
    } finally {
      setSteering(false);
    }
  };

  const isRunning = agentShifts.some((s) => s.status === "running");

  const overviewPanel = agent ? (
    <Stack gap={16}>
      <Surface variant="surface" density="compact">
        <Stack gap={6}>
          <Text variant="cap">Standing Mission</Text>
          <Text>{agent.mission || "No standing mission recorded."}</Text>
        </Stack>
      </Surface>

      {agentWork.length > 0 && (
        <Stack gap={8}>
          <Text variant="cap">Assigned Work ({agentWork.length})</Text>
          <List label="Employee work" divided>
            {agentWork.map((item) => {
              const st = humanWorkStatus(item.status);
              return (
                <ListRow
                  key={item.work_id}
                  title={item.title}
                  description={item.description || `Priority ${item.priority}`}
                  trailing={
                    <Badge tone={st.tone} dot={false}>
                      {st.label}
                    </Badge>
                  }
                />
              );
            })}
          </List>
        </Stack>
      )}

      <Stack gap={8}>
        <Text variant="cap">Recent Work Cycles ({agentShifts.length})</Text>
        {agentShifts.length === 0 ? (
          <EmptyResult empty="No recorded autonomous work cycles yet." />
        ) : (
          <List label="Employee work cycles" divided>
            {agentShifts.slice(0, 8).map((sh) => {
              const st = humanShiftStatus(sh.status);
              const shiftUsage = data.usageRecords.filter((u) => u.shift_id === sh.shift_id);
              const totalTok = shiftUsage.reduce(
                (acc, u) => acc + u.input_tokens + u.output_tokens,
                0,
              );
              const totalCost = shiftUsage.reduce(
                (acc, u) => acc + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
                0,
              );
              const outcomeText = sh.error_code
                ? `Ended with error: ${sh.error_code}`
                : sh.repo_after_sha
                  ? `Published commit ${sh.repo_after_sha.slice(0, 8)}${
                      totalTok > 0
                        ? ` · ${formatTokenCount(totalTok)} tok (${formatMinorAmount(totalCost, "USD", 6)})`
                        : ""
                    }`
                  : totalTok > 0
                    ? `${formatTokenCount(totalTok)} tok · ${formatMinorAmount(totalCost, "USD", 6)}`
                    : "Open full execution trace";
              return (
                <ListRow
                  key={sh.shift_id}
                  title={formatNsDateTime(sh.started_at_ns)}
                  description={outcomeText}
                  trailing={
                    <Badge tone={st.tone} dot={false}>
                      {st.label}
                    </Badge>
                  }
                  actions={
                    <Button
                      size="compact"
                      emphasis="soft"
                      onClick={() => openShiftTrace(sh.shift_id, agent.agent_id)}
                    >
                      Open full trace
                    </Button>
                  }
                />
              );
            })}
          </List>
        )}
      </Stack>

      <DisclosureRow label="Technical details">
        <dl className="sd-impact-dl">
          <dt>Employee ID</dt>
          <dd className="sd-tabular">{agent.agent_id}</dd>
          <dt>Runtime</dt>
          <dd>{`${agent.adapter} · ${agent.provider}`}</dd>
          <dt>Profile</dt>
          <dd>{agent.execution_profile_ref}</dd>
          <dt>Private Desk</dt>
          <dd>Unpublished scratchpad drafts remain private until committed to /repo</dd>
        </dl>
      </DisclosureRow>
    </Stack>
  ) : null;

  const authorityPanel = agent ? (
    <Stack gap={16}>
      <RecordFacts
        source="Observed AI Spend (Post-Hoc)"
        asOf="REQ-FIN-04 telemetry"
        facts={[
          { id: "spend", label: "Observed Spend", value: formatMinorAmount(observedSpend.minor, "USD", 6) },
          { id: "share", label: "Company Share", value: `${observedSpend.pct}%` },
          { id: "tokens", label: "Total Tokens", value: formatTokenCount(observedSpend.tokens) },
        ]}
      />

      <Stack gap={8}>
        <Text variant="cap">Policy Grants &amp; Permissions Boundaries ({agentBindings.length})</Text>
        {agentBindings.length === 0 ? (
          <EmptyResult empty="No explicit policy bindings attached." />
        ) : (
          <List label="Employee policy bindings" divided>
            {agentBindings.map((b) => (
              <ListRow
                key={b.binding_id}
                title={b.policy_name || b.policy_id}
                description={
                  b.statements
                    .slice(0, 2)
                    .map((s) => `${s.effect} ${s.action_pattern}`)
                    .join(" · ") || b.resource_scope
                }
                trailing={
                  <Badge tone={b.binding_kind === "boundary" ? "warning" : "brand"} dot={false}>
                    {b.binding_kind === "boundary" ? "Boundary" : "Grant"}
                  </Badge>
                }
              />
            ))}
          </List>
        )}
      </Stack>

      {agentTimers.length > 0 && (
        <Stack gap={8}>
          <Text variant="cap">Scheduled Routines ({agentTimers.length})</Text>
          <List label="Scheduled routines" divided>
            {agentTimers.map((tm) => (
              <ListRow
                key={tm.timer_id}
                title={tm.label.replace(/[-_]+/g, " ")}
                description={humanCron(tm.cron_expr)}
                trailing={
                  <Badge tone="neutral" dot={false}>
                    {tm.status}
                  </Badge>
                }
              />
            ))}
          </List>
        </Stack>
      )}

      <Inline justify="end">
        <Button
          size="compact"
          emphasis="filled"
          tone="brand"
          onClick={() => openCharterAuthority(agent.agent_id)}
        >
          Open Charter &amp; full authority view
        </Button>
      </Inline>
    </Stack>
  ) : null;

  const filesPanel = agent ? (
    <Stack gap={12}>
      <Text variant="help">
        Published workspace files for {agentDisplayName(agent)}. Unpublished scratchpad drafts stay private to the employee.
      </Text>
      {agentFiles.length === 0 ? (
        <EmptyResult empty="No published files in this employee workspace yet." />
      ) : (
        <List label="Employee files" divided>
          {agentFiles.map((f) => (
            <ListRow
              key={f.path}
              title={f.path.replace(`agents/${agent.agent_id}/`, "")}
              description={`${f.size_bytes.toLocaleString()} bytes`}
              onActivate={() => void handleOpenFile(f.path)}
              actions={
                <Button
                  size="compact"
                  emphasis="quiet"
                  onClick={() => {
                    closeEmployeeDesk();
                    openRepoFile(f.path);
                  }}
                >
                  Open in Repo
                </Button>
              }
            />
          ))}
        </List>
      )}
      {loadingFile && <Text variant="help">Loading file...</Text>}
      {selectedFile && !loadingFile && (
        <Stack gap={8}>
          <Inline justify="between" align="center">
            <Text variant="cap">{selectedFile.path}</Text>
            {selectedFile.path.endsWith(".md") && (
              <Button size="compact" emphasis="quiet" onClick={() => setRawMarkdown((v) => !v)}>
                {rawMarkdown ? "Rendered" : "Raw"}
              </Button>
            )}
          </Inline>
          {selectedFile.path.endsWith(".md") && !rawMarkdown ? (
            <Surface variant="surface" density="compact">
              <MarkdownView content={selectedFile.content} />
            </Surface>
          ) : (
            <CodeBlock code={selectedFile.content} language="markdown" />
          )}
        </Stack>
      )}
    </Stack>
  ) : null;

  const steerControls = agent ? (
    <Stack gap={12}>
      <SegmentedControl
        label="Delivery mode"
        value={steerMode}
        onValueChange={(v) => setSteerMode(v as "follow_up" | "interrupt_redirect")}
        options={[
          { id: "follow_up", label: "Queue follow-up" },
          { id: "interrupt_redirect", label: "Interrupt & redirect" },
        ]}
      />
      <Textarea
        label={`Directive for ${agentDisplayName(agent)}`}
        placeholder="Provide clear direction or constraint..."
        rows={4}
        value={steerMsg}
        onChange={(e) => setSteerMsg(e.target.value)}
      />
      <Inline justify="end">
        <Button
          emphasis="filled"
          tone={steerMode === "interrupt_redirect" ? "danger" : "brand"}
          pending={steering}
          disabled={!steerMsg.trim() || agent.status === "retired"}
          onClick={() => void handleSteer()}
        >
          {steerMode === "interrupt_redirect" ? "Interrupt & redirect" : "Send follow-up"}
        </Button>
      </Inline>
    </Stack>
  ) : null;

  const steerPanel = agent ? (
    isCeo ? (
      steerControls
    ) : (
      <Stack gap={16}>
        <Notice
          tone="brand"
          title="Coordinate routine direction through your Executive Lead"
          action={
            <Button
              size="compact"
              emphasis="filled"
              tone="brand"
              onClick={() => {
                closeEmployeeDesk();
                openDirectCeo({
                  contextLabel: `Regarding ${agentDisplayName(agent)}`,
                  initialText: `Coordinate with ${agentDisplayName(agent)} on: `,
                });
              }}
            >
              Direct CEO instead
            </Button>
          }
        >
          Routing work through your Executive Lead keeps delegation hierarchies, priorities, and reviews coherent across the company.
        </Notice>
        <div className="sd-override-box">
          <DisclosureRow label="Emergency Board override (direct specialist steering)">
            <Stack gap={12}>
              <Text variant="help">
                Bypasses your Executive Lead and injects a Board directive directly into {agentDisplayName(agent)}&apos;s wake queue. Audited in the governance log.
              </Text>
              {steerControls}
            </Stack>
          </DisclosureRow>
        </div>
      </Stack>
    )
  ) : null;

  return (
    <Sheet
      open={Boolean(agent)}
      onOpenChange={(open) => {
        if (!open) closeEmployeeDesk();
      }}
      title={agent ? agentDisplayName(agent) : "Employee Desk"}
      description={
        agent
          ? `${agentRoleLabel(agent, isCeo ? "Primary Executive" : "Autonomous Specialist")} · ${
              agent.status === "retired" ? "Retired" : isRunning ? "Currently working" : "Ready"
            }`
          : undefined
      }
    >
      {agent && (
        <Stack gap={16}>
          <Inline justify="between" align="center" gap={8}>
            <Inline gap={8} align="center">
              <AgentAvatar
                {...avatarPropsForAgent(agent.agent_id, data.agents)}
                size={34}
                state={isRunning ? "working" : "ready"}
              />
              <Stack gap={2}>
                <Text className="sd-label">{agentDisplayName(agent)}</Text>
                <Text variant="help">
                  {agentRoleLabel(agent, isCeo ? "Primary Executive" : "Autonomous Specialist")} ·{" "}
                  {agent.status === "active"
                    ? isRunning
                      ? "Active work cycle in progress"
                      : "Standing by on schedule"
                    : "Retired (historical custody record)"}
                </Text>
              </Stack>
            </Inline>
            <Button
              size="compact"
              emphasis="quiet"
              onClick={() => openCharterAuthority(agent.agent_id)}
            >
              Authority
            </Button>
          </Inline>

          <Tabs
            label="Employee desk sections"
            presentation="underline"
            value={tab}
            onValueChange={setTab}
            items={[
              { id: "overview", label: "Overview", panel: overviewPanel },
              { id: "authority", label: "Authority", panel: authorityPanel },
              { id: "files", label: "Files", panel: filesPanel },
              { id: "steer", label: "Direct", panel: steerPanel },
            ]}
          />
        </Stack>
      )}
    </Sheet>
  );
}
