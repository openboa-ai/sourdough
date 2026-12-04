import { useCallback, useEffect, useState } from "react";
import type { DataColumn, DataRow, TraceEvent } from "@openboa/yogurt";
import { AgentRow } from "@openboa/yogurt/agent-row";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { Card } from "@openboa/yogurt/card";
import { CodeBlock } from "@openboa/yogurt/code-block";
import { DataTable } from "@openboa/yogurt/data-table";
import { EmptyResult } from "@openboa/yogurt/empty-result";
import { Inline } from "@openboa/yogurt/inline";
import { List } from "@openboa/yogurt/list";
import { ListRow } from "@openboa/yogurt/list-row";
import { Notice } from "@openboa/yogurt/notice";
import { RecordFacts } from "@openboa/yogurt/record-facts";
import { SegmentedControl } from "@openboa/yogurt/segmented-control";
import { Sheet } from "@openboa/yogurt/sheet";
import { Stack } from "@openboa/yogurt/stack";
import { Tabs } from "@openboa/yogurt/tabs";
import { Text } from "@openboa/yogurt/text";
import { TextField } from "@openboa/yogurt/text-field";
import { PageHeader } from "@openboa/yogurt/top";
import { Trace } from "@openboa/yogurt/trace";
import type {
  RepoCommitItem,
  RepoFileContent,
  RepoFileEntry,
  ShiftTranscript,
} from "../api/types";
import { useCompany } from "../state/companyStore";
import { avatarForAgent, formatMinorAmount, formatNsDateTime, formatTokenCount } from "../state/format";

export function TeamRepoWorkspace() {
  const { client, data, refreshAll, pushToast } = useCompany();
  const [activeTab, setActiveTab] = useState("employees");
  const [selectedAgentId, setSelectedAgentId] = useState<string>("");
  const [steerMode, setSteerMode] = useState<"follow_up" | "interrupt_redirect">("follow_up");
  const [steerMsg, setSteerMsg] = useState("");
  const [steering, setSteering] = useState(false);

  const [transcript, setTranscript] = useState<ShiftTranscript | null>(null);
  const [transcriptOpen, setTranscriptOpen] = useState(false);

  const [repoFiles, setRepoFiles] = useState<RepoFileEntry[]>([]);
  const [repoCommits, setRepoCommits] = useState<RepoCommitItem[]>([]);
  const [selectedFile, setSelectedFile] = useState<RepoFileContent | null>(null);
  const [selectedDiff, setSelectedDiff] = useState<string | null>(null);
  const [rollbackSha, setRollbackSha] = useState("");
  const [rollbackReason, setRollbackReason] = useState("");
  const [rollbackConfirm, setRollbackConfirm] = useState(false);
  const [rollingBack, setRollingBack] = useState(false);

  const selectedAgent =
    data.agents.find((a) => a.agent_id === selectedAgentId) ?? data.agents[0] ?? null;

  const loadRepo = useCallback(async () => {
    if (!client) return;
    try {
      const [filesRes, logRes] = await Promise.all([
        client.listRepoFiles("main"),
        client.listRepoLog(25),
      ]);
      setRepoFiles(filesRes.files ?? []);
      setRepoCommits(logRes.commits ?? []);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Failed to load /repo state.");
    }
  }, [client, pushToast]);

  useEffect(() => {
    if (activeTab === "repo") {
      void loadRepo();
    }
  }, [activeTab, loadRepo]);

  const handleOpenFile = async (path: string) => {
    if (!client) return;
    try {
      const file = await client.readRepoFile(path, "main");
      setSelectedFile(file);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : `Cannot read ${path}.`);
    }
  };

  const handleShowCommitDiff = async (commit: RepoCommitItem, idx: number) => {
    if (!client) return;
    const prev = repoCommits[idx + 1];
    if (!prev) {
      setSelectedDiff("Initial commit — no parent diff.");
      return;
    }
    try {
      const res = await client.diffRepo(prev.sha, commit.sha);
      setSelectedDiff(res.diff || "(empty diff)");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Failed to compute commit diff.");
    }
  };

  const handleSteer = async () => {
    if (!client || !selectedAgent || !steerMsg.trim()) return;
    setSteering(true);
    try {
      const res = await client.steerAgent(selectedAgent.agent_id, steerMode, steerMsg.trim());
      setSteerMsg("");
      pushToast(
        res.interrupted_shift_id
          ? `Interrupted ${res.interrupted_shift_id} and steered @${selectedAgent.agent_id}.`
          : `Queued ${steerMode} directive for @${selectedAgent.agent_id}.`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Agent steer failed.");
    } finally {
      setSteering(false);
    }
  };

  const handleOpenTranscript = async (shiftId: string) => {
    if (!client) return;
    try {
      const tr = await client.getShiftTranscript(shiftId);
      setTranscript(tr);
      setTranscriptOpen(true);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Failed to load Shift transcript.");
    }
  };

  const handleRollback = async () => {
    if (!client || !selectedAgent || !rollbackSha.trim()) return;
    setRollingBack(true);
    try {
      const res = await client.rollbackAgentRepo(
        selectedAgent.agent_id,
        rollbackSha.trim(),
        rollbackReason.trim() || "Board workspace rollback",
      );
      pushToast(`Rolled back agents/${res.agent_id}/ to ${res.target_sha.slice(0, 8)}.`);
      setRollbackConfirm(false);
      setRollbackSha("");
      setRollbackReason("");
      await loadRepo();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Scoped rollback failed.");
    } finally {
      setRollingBack(false);
    }
  };

  const shiftColumns: DataColumn[] = [
    { id: "shift", label: "Shift ID", kind: "identity" },
    { id: "agent", label: "Employee" },
    { id: "status", label: "Status" },
    { id: "started", label: "Started" },
    { id: "action", label: "Transcript", kind: "actions", align: "end" },
  ];

  const shiftRows: DataRow[] = data.shifts.map((s) => ({
    id: s.shift_id,
    cells: {
      shift: <span className="sd-mono">{s.shift_id}</span>,
      agent: `@${s.agent_id}`,
      status: (
        <Badge
          tone={
            s.status === "succeeded"
              ? "success"
              : s.status === "running"
                ? "brand"
                : s.status === "failed" || s.status === "timed_out"
                  ? "danger"
                  : "warning"
          }
        >
          {s.status}
        </Badge>
      ),
      started: formatNsDateTime(s.started_at_ns),
      action: (
        <Button size="compact" emphasis="soft" onClick={() => void handleOpenTranscript(s.shift_id)}>
          Inspect
        </Button>
      ),
    },
  }));

  const runningSet = new Set(data.shifts.filter((s) => s.status === "running").map((s) => s.agent_id));
  const agentTimers = selectedAgent
    ? data.timers.filter((t) => t.agent_id === selectedAgent.agent_id)
    : [];

  const employeesPanel = (
    <Stack gap={16}>
      <div className="sd-grid-split">
        <Card title="Employees" density="compact">
          {data.agents.length === 0 ? (
            <EmptyResult empty="No employees registered." />
          ) : (
            <List label="Employee roster" divided>
              {data.agents.map((ag) => (
                <AgentRow
                  key={ag.agent_id}
                  current={selectedAgent?.agent_id === ag.agent_id}
                  agent={{
                    id: ag.agent_id,
                    name: ag.display_name,
                    role: `@${ag.agent_id} · ${ag.adapter}/${ag.provider}`,
                    state:
                      ag.status !== "active"
                        ? "blocked"
                        : runningSet.has(ag.agent_id)
                          ? "working"
                          : "ready",
                    art: avatarForAgent(ag.agent_id),
                  }}
                  onSelect={setSelectedAgentId}
                />
              ))}
            </List>
          )}
        </Card>

        <Card
          title={selectedAgent ? `${selectedAgent.display_name} (@${selectedAgent.agent_id})` : "Employee Inspector"}
          description={selectedAgent?.mission || "Select an employee to inspect profile, timers, and steer controls."}
          headerAction={
            selectedAgent && (
              <Badge tone={selectedAgent.status === "active" ? "success" : "neutral"}>
                {selectedAgent.status}
              </Badge>
            )
          }
        >
          {!selectedAgent ? (
            <EmptyResult empty="Select an employee from the roster." />
          ) : (
            <Stack gap={16}>
              <RecordFacts
                source="agents"
                asOf={selectedAgent.status}
                facts={[
                  { id: "adapter", label: "Immutable Adapter", value: selectedAgent.adapter },
                  { id: "provider", label: "Immutable Provider", value: selectedAgent.provider },
                  { id: "profile", label: "Execution Profile", value: selectedAgent.execution_profile_ref },
                  { id: "dir", label: "Workspace Dir", value: selectedAgent.agent_dir },
                ]}
              />

              <Stack gap={8}>
                <Text variant="cap">Scheduled Timers ({agentTimers.length})</Text>
                {agentTimers.length === 0 ? (
                  <Text variant="help">No active timers scheduled for this employee.</Text>
                ) : (
                  <List label="Employee timers" divided>
                    {agentTimers.map((t) => (
                      <ListRow
                        key={t.timer_id}
                        title={t.label}
                        description={t.cron_expr ? `Cron: ${t.cron_expr}` : t.kind}
                        trailing={<Badge tone="neutral" dot={false}>{t.status}</Badge>}
                      />
                    ))}
                  </List>
                )}
              </Stack>

              <div className="sd-decision-well">
                <Text variant="cap">3-Mode Operator Steer</Text>
                <SegmentedControl
                  label="Steer mode"
                  value={steerMode}
                  onValueChange={(v) => setSteerMode(v as "follow_up" | "interrupt_redirect")}
                  options={[
                    { id: "follow_up", label: "Follow-up (priority 0)" },
                    { id: "interrupt_redirect", label: "Interrupt & Redirect" },
                  ]}
                />
                <Inline gap={8} align="end" wrap>
                  <TextField
                    label="Board directive"
                    placeholder={`Directive for @${selectedAgent.agent_id}...`}
                    value={steerMsg}
                    onChange={(e) => setSteerMsg(e.target.value)}
                  />
                  <Button
                    tone="brand"
                    pending={steering}
                    pendingLabel="Sending"
                    disabled={!steerMsg.trim()}
                    onClick={() => void handleSteer()}
                  >
                    Send steer
                  </Button>
                </Inline>
              </div>
            </Stack>
          )}
        </Card>
      </div>

      <Card title="Recent Shifts" description="Inspect structured execution transcripts, audit entries, and token usage.">
        {shiftRows.length === 0 ? (
          <EmptyResult empty="No Shifts executed yet." />
        ) : (
          <div className="sd-table-scroll">
            <DataTable caption="Recent agent Shifts" columns={shiftColumns} rows={shiftRows} />
          </div>
        )}
      </Card>
    </Stack>
  );

  const repoPanel = (
    <Stack gap={16}>
      <div className="sd-grid-split">
        <Card
          title="Company /repo Tree"
          density="compact"
          headerAction={
            <Button size="compact" emphasis="quiet" onClick={() => void loadRepo()}>
              Reload
            </Button>
          }
        >
          {repoFiles.length === 0 ? (
            <EmptyResult empty="Repository has no files on main yet." />
          ) : (
            <List label="Repository files" divided>
              {repoFiles.map((f) => (
                <ListRow
                  key={f.path}
                  title={f.path}
                  description={`${f.size_bytes.toLocaleString()} bytes`}
                  current={selectedFile?.path === f.path}
                  onActivate={() => void handleOpenFile(f.path)}
                />
              ))}
            </List>
          )}
        </Card>

        <Card
          title={selectedFile ? selectedFile.path : "File Viewer"}
          description={selectedFile ? `ref: ${selectedFile.ref} · ${selectedFile.size_bytes.toLocaleString()} bytes` : "Select any file from /repo to inspect UTF-8 contents (256 KiB cap)."}
          headerAction={
            selectedFile?.truncated ? <Badge tone="warning">Truncated at 256 KiB</Badge> : undefined
          }
        >
          {selectedFile ? (
            <CodeBlock
              code={selectedFile.content}
              language={selectedFile.path.endsWith(".json") ? "json" : "markdown"}
            />
          ) : (
            <EmptyResult empty="Choose a file on the left to read." />
          )}
        </Card>
      </div>

      <div className="sd-grid-two">
        <Card title="Commit History (main)" description="Click any commit to inspect its unified Git diff.">
          {repoCommits.length === 0 ? (
            <EmptyResult empty="No commits found." />
          ) : (
            <List label="Repository commits" divided>
              {repoCommits.map((c, idx) => (
                <ListRow
                  key={c.sha}
                  title={c.subject}
                  description={`${c.sha.slice(0, 8)} · ${c.author_name} · ${formatNsDateTime(c.timestamp_ns)}`}
                  actions={
                    <Inline gap={6}>
                      <Button size="compact" emphasis="quiet" onClick={() => void handleShowCommitDiff(c, idx)}>
                        Diff
                      </Button>
                      <Button size="compact" emphasis="soft" onClick={() => setRollbackSha(c.sha)}>
                        Use SHA
                      </Button>
                    </Inline>
                  }
                />
              ))}
            </List>
          )}
          {selectedDiff !== null && (
            <Stack gap={6}>
              <Text variant="cap">Commit Diff</Text>
              <CodeBlock code={selectedDiff} language="diff" />
            </Stack>
          )}
        </Card>

        <Card
          title="Scoped Agent Workspace Rollback"
          description="Restores strictly /repo/agents/<agent_id>/ to a prior commit SHA with an immutable audit entry."
        >
          <Stack gap={12}>
            <TextField
              label="Target Agent Workspace"
              value={selectedAgent ? `agents/${selectedAgent.agent_id}/` : "Select employee in first tab"}
              readOnly
            />
            <TextField
              label="Target commit SHA"
              placeholder="Paste commit SHA or click 'Use SHA'"
              value={rollbackSha}
              onChange={(e) => setRollbackSha(e.target.value)}
            />
            <TextField
              label="Audit reason"
              placeholder="Why are we rolling back this employee workspace?"
              value={rollbackReason}
              onChange={(e) => setRollbackReason(e.target.value)}
            />
            {!rollbackConfirm ? (
              <Inline justify="end">
                <Button
                  tone="danger"
                  emphasis="soft"
                  disabled={!selectedAgent || !rollbackSha.trim()}
                  onClick={() => setRollbackConfirm(true)}
                >
                  Prepare rollback
                </Button>
              </Inline>
            ) : (
              <div className="sd-decision-well">
                <Notice tone="warning" title={`Confirm rollback of agents/${selectedAgent?.agent_id}/`}>
                  Only files inside agents/{selectedAgent?.agent_id}/ will revert to {rollbackSha.slice(0, 8)}.
                </Notice>
                <Inline justify="end" gap={8}>
                  <Button size="compact" emphasis="soft" onClick={() => setRollbackConfirm(false)}>
                    Cancel
                  </Button>
                  <Button
                    size="compact"
                    tone="danger"
                    pending={rollingBack}
                    pendingLabel="Rolling back"
                    onClick={() => void handleRollback()}
                  >
                    Confirm rollback
                  </Button>
                </Inline>
              </div>
            )}
          </Stack>
        </Card>
      </div>
    </Stack>
  );

  const traceEvents: TraceEvent[] = transcript
    ? [
        ...transcript.session_entries.map((entry, idx) => ({
          id: `sess-${idx}`,
          title: `Session: ${entry.kind}`,
          detail: JSON.stringify(entry.data),
          state: (entry.kind === "error" ? "failed" : "complete") as TraceEvent["state"],
          index: formatNsDateTime(entry.occurred_at_ns),
        })),
        ...transcript.audit_entries.map((a) => ({
          id: a.audit_id,
          title: `Audit: ${a.action} (${a.outcome})`,
          detail: `${a.resource} · ${a.reason_code}`,
          state: (a.outcome === "allowed" ? "complete" : "flagged") as TraceEvent["state"],
          index: formatNsDateTime(a.occurred_at_ns),
        })),
      ]
    : [];

  return (
    <Stack gap={24}>
      <PageHeader
        eyebrow="Workforce & Versioned State"
        title="Team & Repo"
        detail="Inspect employee identities, Shift execution transcripts, 3-Mode Steer directives, and the unified /repo Git repository."
      />

      <Tabs
        label="Team and repository sections"
        presentation="underline"
        value={activeTab}
        onValueChange={setActiveTab}
        items={[
          { id: "employees", label: "Employees & Shifts", icon: "person", panel: employeesPanel },
          { id: "repo", label: "Repository (/repo)", icon: "folder", panel: repoPanel },
        ]}
      />

      <Sheet
        open={transcriptOpen}
        onOpenChange={setTranscriptOpen}
        title={transcript ? `Shift Transcript · ${transcript.shift.shift_id}` : "Shift Transcript"}
        description={
          transcript
            ? `Employee @${transcript.shift.agent_id} · status: ${transcript.shift.status}`
            : undefined
        }
      >
        {transcript && (
          <Stack gap={16}>
            <RecordFacts
              source="shifts"
              asOf={transcript.shift.status}
              facts={[
                { id: "agent", label: "Employee", value: `@${transcript.shift.agent_id}` },
                { id: "fence", label: "Fencing Token", value: String(transcript.shift.fencing_token) },
                { id: "before", label: "Repo Before", value: transcript.shift.repo_before_sha?.slice(0, 8) ?? "—" },
                { id: "after", label: "Repo After", value: transcript.shift.repo_after_sha?.slice(0, 8) ?? "—" },
              ]}
            />

            {transcript.usage.length > 0 && (
              <Stack gap={8}>
                <Text variant="cap">Token &amp; Cost Usage</Text>
                {transcript.usage.map((u) => (
                  <RecordFacts
                    key={u.usage_id}
                    source={`${u.provider}/${u.model}`}
                    asOf={u.billing_mode}
                    facts={[
                      { id: "in", label: "Input Tokens", value: formatTokenCount(u.input_tokens) },
                      { id: "out", label: "Output Tokens", value: formatTokenCount(u.output_tokens) },
                      {
                        id: "cost",
                        label: "Cost",
                        value:
                          u.billing_mode === "api_usage" && u.cost_minor !== null
                            ? formatMinorAmount(u.cost_minor, u.currency ?? "USD", u.minor_exponent ?? 6)
                            : "Subscription (fixed)",
                      },
                    ]}
                  />
                ))}
              </Stack>
            )}

            <Stack gap={8}>
              <Text variant="cap">Session &amp; Audit Timeline</Text>
              {traceEvents.length === 0 ? (
                <EmptyResult empty="No session or audit entries recorded for this Shift." />
              ) : (
                <Trace label="Shift execution trace" events={traceEvents} />
              )}
            </Stack>
          </Stack>
        )}
      </Sheet>
    </Stack>
  );
}
