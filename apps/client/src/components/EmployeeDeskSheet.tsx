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
  RecordFacts,
  SegmentedControl,
  Sheet,
  Stack,
  Surface,
  Tabs,
  Text,
  Textarea,
  Trace,
  type TraceEvent,
} from "@openboa/yogurt";
import type { RepoFileContent, ShiftTranscript } from "../api/types";
import { useCompany } from "../state/companyStore";
import {
  avatarForAgent,
  formatMinorAmount,
  formatNsDateTime,
  formatNsTime,
  formatTokenCount,
  humanCron,
  humanShiftStatus,
  humanWorkStatus,
} from "../state/format";

export function EmployeeDeskSheet() {
  const {
    client,
    data,
    inspectedAgentId,
    closeEmployeeDesk,
    openRepoFile,
    refreshAll,
    pushToast,
  } = useCompany();

  const [tab, setTab] = useState("overview");
  const [selectedShiftId, setSelectedShiftId] = useState<string | null>(null);
  const [transcript, setTranscript] = useState<ShiftTranscript | null>(null);
  const [loadingTranscript, setLoadingTranscript] = useState(false);

  const [selectedFile, setSelectedFile] = useState<RepoFileContent | null>(null);
  const [loadingFile, setLoadingFile] = useState(false);

  const [steerMode, setSteerMode] = useState<"follow_up" | "interrupt_redirect">("follow_up");
  const [steerMsg, setSteerMsg] = useState("");
  const [steering, setSteering] = useState(false);

  const agent = useMemo(
    () => data.agents.find((a) => a.agent_id === inspectedAgentId) ?? null,
    [data.agents, inspectedAgentId],
  );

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
  const agentFiles = useMemo(() => {
    if (!agent) return [];
    const prefix = `agents/${agent.agent_id}/`;
    return data.repoFiles.filter((f) => f.kind === "file" && f.path.startsWith(prefix));
  }, [data.repoFiles, agent]);

  useEffect(() => {
    setTab("overview");
    setSelectedShiftId(null);
    setTranscript(null);
    setSelectedFile(null);
    setSteerMsg("");
    setSteerMode("follow_up");
  }, [inspectedAgentId]);

  const handleInspectShift = async (shiftId: string) => {
    if (!client) return;
    if (selectedShiftId === shiftId) {
      setSelectedShiftId(null);
      setTranscript(null);
      return;
    }
    setSelectedShiftId(shiftId);
    setLoadingTranscript(true);
    try {
      const tr = await client.getShiftTranscript(shiftId);
      setTranscript(tr);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not load execution trace.");
    } finally {
      setLoadingTranscript(false);
    }
  };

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
        res.interrupted_shift_id
          ? `Interrupted active Shift and redirected ${agent.display_name}.`
          : `Queued priority follow-up for ${agent.display_name}.`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not direct employee.");
    } finally {
      setSteering(false);
    }
  };

  const traceEvents: TraceEvent[] = useMemo(() => {
    if (!transcript) return [];
    const evs: TraceEvent[] = [];
    transcript.session_entries.forEach((s, idx) => {
      evs.push({
        id: `sess-${idx}`,
        index: formatNsTime(s.occurred_at_ns),
        title: `Session · ${s.kind.replace(/_/g, " ")}`,
        state: s.kind.includes("fail") || s.kind.includes("error") ? "flagged" : "complete",
        detail: JSON.stringify(s.data, null, 2),
      });
    });
    transcript.audit_entries.forEach((a) => {
      evs.push({
        id: a.audit_id,
        index: formatNsTime(a.occurred_at_ns),
        title: `${a.action} (${a.outcome})`,
        state: a.outcome === "allowed" ? "complete" : "flagged",
        detail: `${a.resource} · ${a.reason_code}`,
      });
    });
    return evs;
  }, [transcript]);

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

      <Stack gap={8}>
        <Text variant="cap">Recent Shifts ({agentShifts.length})</Text>
        {agentShifts.length === 0 ? (
          <EmptyResult empty="No recorded Shifts yet." />
        ) : (
          <List label="Employee Shifts" divided>
            {agentShifts.slice(0, 10).map((sh) => {
              const st = humanShiftStatus(sh.status);
              const expanded = selectedShiftId === sh.shift_id;
              return (
                <ListRow
                  key={sh.shift_id}
                  title={formatNsDateTime(sh.started_at_ns)}
                  description={sh.error_code ? `Error: ${sh.error_code}` : "Click to inspect execution trace"}
                  trailing={
                    <Badge tone={st.tone} dot={false}>
                      {st.label}
                    </Badge>
                  }
                  actions={
                    <Button
                      size="compact"
                      emphasis={expanded ? "soft" : "quiet"}
                      onClick={() => void handleInspectShift(sh.shift_id)}
                    >
                      {expanded ? "Hide trace" : "Trace"}
                    </Button>
                  }
                />
              );
            })}
          </List>
        )}
      </Stack>

      {selectedShiftId && (
        <Surface variant="outlined" density="compact">
          {loadingTranscript ? (
            <Text variant="help">Loading Shift trace...</Text>
          ) : transcript ? (
            <Stack gap={12}>
              <Text variant="cap">Shift Execution Trace</Text>
              {transcript.usage.length > 0 && (
                <RecordFacts
                  source={`${transcript.usage[0].provider} / ${transcript.usage[0].model}`}
                  asOf={transcript.usage[0].billing_mode === "api_usage" ? "Variable API" : "Subscription"}
                  facts={[
                    {
                      id: "tokens",
                      label: "Tokens (In / Out)",
                      value: `${formatTokenCount(transcript.usage[0].input_tokens)} / ${formatTokenCount(transcript.usage[0].output_tokens)}`,
                    },
                    {
                      id: "cost",
                      label: "AI Spend",
                      value:
                        transcript.usage[0].billing_mode === "api_usage" &&
                        transcript.usage[0].cost_minor !== null
                          ? formatMinorAmount(
                              transcript.usage[0].cost_minor,
                              transcript.usage[0].currency ?? "USD",
                              transcript.usage[0].minor_exponent ?? 6,
                            )
                          : "Included in subscription",
                    },
                  ]}
                />
              )}
              {traceEvents.length === 0 ? (
                <Text variant="help">No trace events recorded for this Shift.</Text>
              ) : (
                <Trace label="Shift execution trace" events={traceEvents} />
              )}
              <DisclosureRow label="Technical details">
                <dl className="sd-impact-dl">
                  <dt>Shift ID</dt>
                  <dd className="sd-tabular">{transcript.shift.shift_id}</dd>
                  <dt>Fencing token</dt>
                  <dd className="sd-tabular">{transcript.shift.fencing_token}</dd>
                  <dt>Repo commit</dt>
                  <dd className="sd-tabular">{transcript.shift.repo_after_sha?.slice(0, 8) ?? "—"}</dd>
                </dl>
              </DisclosureRow>
            </Stack>
          ) : null}
        </Surface>
      )}

      <DisclosureRow label="Technical details">
        <dl className="sd-impact-dl">
          <dt>Employee ID</dt>
          <dd className="sd-tabular">{agent.agent_id}</dd>
          <dt>Runtime</dt>
          <dd>{`${agent.adapter} · ${agent.provider}`}</dd>
          <dt>Profile</dt>
          <dd>{agent.execution_profile_ref}</dd>
          <dt>Private Desk</dt>
          <dd>Isolated drafts remain private until published to /repo</dd>
        </dl>
      </DisclosureRow>
    </Stack>
  ) : null;

  const filesPanel = agent ? (
    <Stack gap={12}>
      <Text variant="help">
        Published workspace files for {agent.display_name}. Unpublished scratchpad drafts stay private to the employee.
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
        <Stack gap={6}>
          <Text variant="cap">{selectedFile.path}</Text>
          <CodeBlock code={selectedFile.content} language="markdown" />
        </Stack>
      )}
    </Stack>
  ) : null;

  const steerPanel = agent ? (
    <Stack gap={12}>
      <Text variant="help">
        Routine goals are normally delegated through your Executive Lead. Use direct steering only when Board intervention is needed.
      </Text>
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
        label={`Directive for ${agent.display_name}`}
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
          disabled={!steerMsg.trim()}
          onClick={() => void handleSteer()}
        >
          {steerMode === "interrupt_redirect" ? "Interrupt & redirect" : "Send follow-up"}
        </Button>
      </Inline>
    </Stack>
  ) : null;

  return (
    <Sheet
      open={Boolean(agent)}
      onOpenChange={(open) => {
        if (!open) closeEmployeeDesk();
      }}
      title={agent ? agent.display_name : "Employee Desk"}
      description={
        agent
          ? `${agent.agent_id === "ceo" ? "Primary Executive" : "Autonomous Specialist"} · ${
              isRunning ? "Currently working" : "Ready"
            }`
          : undefined
      }
    >
      {agent && (
        <Stack gap={16}>
          <Inline gap={8} align="center">
            <AgentAvatar
              agent={avatarForAgent(agent.agent_id)}
              size={34}
              state={isRunning ? "working" : "ready"}
            />
            <Stack gap={2}>
              <Text className="sd-label">{agent.display_name}</Text>
              <Text variant="help">
                {agent.status === "active"
                  ? isRunning
                    ? "Active Shift in progress"
                    : "Standing by on schedule"
                  : agent.status}
              </Text>
            </Stack>
          </Inline>

          <Tabs
            label="Employee desk sections"
            presentation="underline"
            value={tab}
            onValueChange={setTab}
            items={[
              { id: "overview", label: "Overview & Shifts", panel: overviewPanel },
              { id: "files", label: "Files", panel: filesPanel },
              { id: "steer", label: "Direct", panel: steerPanel },
            ]}
          />
        </Stack>
      )}
    </Sheet>
  );
}
