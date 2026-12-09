import { Button, EmptyResult, Select, Status, TextField } from "@openboa/yogurt";
import { useMemo, useState } from "react";
import type { AgentItem, ShiftItem, TimerItem, WorkItem } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  formatFutureRelativeNs,
  formatNsDateTime,
  humanActorName,
  humanCron,
  normalizeAgentId,
} from "../../state/format";
import { deriveAvatarStateForAgent } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";

export interface WorkRoutinesViewProps {
  timers: TimerItem[];
  agents: AgentItem[];
  workItems: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
  onOpenEmployeeDesk: (agentId: string) => void;
}

export function WorkRoutinesView({
  timers,
  agents,
  workItems,
  shifts,
  activePauses,
  onOpenEmployeeDesk,
}: WorkRoutinesViewProps) {
  const { client, connected, refreshAll, pushToast } = useCompany();
  const activeAgents = useMemo(() => activeAgentsOnly(agents), [agents]);

  const [adding, setAdding] = useState(false);
  const [ownerId, setOwnerId] = useState(activeAgents[0]?.agent_id ?? "");
  const [label, setLabel] = useState("");
  const [cronExpr, setCronExpr] = useState("*/30 * * * *");
  const [busyId, setBusyId] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const selectedOwner = ownerId || activeAgents[0]?.agent_id || "";

  const handleCreateRoutine = async () => {
    if (!client || !connected) return;
    if (!selectedOwner || !label.trim() || !cronExpr.trim()) {
      pushToast("Select an owner, label, and cron expression.");
      return;
    }
    setSubmitting(true);
    try {
      await client.callAction("timer.set", {
        mode: "recurring",
        agent_id: selectedOwner,
        label: label.trim(),
        cron_expr: cronExpr.trim(),
      });
      setLabel("");
      setAdding(false);
      pushToast(`Scheduled routine "${label.trim()}".`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not create routine.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleCancelRoutine = async (timerId: string, routineLabel: string) => {
    if (!client || !connected) return;
    setBusyId(timerId);
    try {
      await client.callAction("timer.set", { mode: "cancel", timer_id: timerId });
      pushToast(`Cancelled routine "${routineLabel}".`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not cancel routine.");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <div className="sd-section-head">
        <span className="sd-section-title">Scheduled routines ({timers.length})</span>
        {activeAgents.length > 0 && (
          <Button
            type="button"
            size="compact"
            emphasis={adding ? "quiet" : "soft"}
            disabled={!connected}
            onClick={() => setAdding((v) => !v)}
          >
            {adding ? "Close" : "New routine"}
          </Button>
        )}
      </div>

      {adding && (
        <div
          className="sd-settings-section"
          style={{
            padding: 14,
            display: "flex",
            gap: 10,
            flexWrap: "wrap",
            alignItems: "flex-end",
          }}
        >
          <Select
            label="Owner"
            size="compact"
            options={activeAgents.map((a) => ({
              id: a.agent_id,
              label: agentDisplayName(a),
            }))}
            value={selectedOwner}
            onValueChange={setOwnerId}
          />
          <TextField
            label="Routine label"
            size="compact"
            placeholder="weekly-retro"
            value={label}
            onChange={(e) => setLabel(e.target.value)}
          />
          <TextField
            label="Cron (UTC)"
            size="compact"
            placeholder="0 9 * * 1"
            value={cronExpr}
            onChange={(e) => setCronExpr(e.target.value)}
          />
          <Button
            type="button"
            size="compact"
            emphasis="filled"
            tone="brand"
            disabled={submitting || !connected}
            onClick={() => void handleCreateRoutine()}
          >
            {submitting ? "Creating…" : "Create routine"}
          </Button>
        </div>
      )}

      {timers.length === 0 ? (
        <div style={{ padding: 28 }}>
          <EmptyResult empty="No scheduled routines configured yet." />
        </div>
      ) : (
        <div className="sd-table-scroll">
          <table className="sd-data-table">
            <thead>
              <tr>
                <th scope="col">Routine</th>
                <th scope="col">Owner</th>
                <th scope="col">Cadence</th>
                <th scope="col">Next Wake</th>
                <th scope="col">Status</th>
                <th scope="col" data-align="right">
                  Action
                </th>
              </tr>
            </thead>
            <tbody>
              {timers.map((t) => {
                const rowOwner = normalizeAgentId(t.agent_id);
                const rel = formatFutureRelativeNs(t.due_at_ns);
                return (
                  <tr
                    key={t.timer_id}
                    data-clickable={rowOwner ? "true" : undefined}
                    onClick={() => rowOwner && onOpenEmployeeDesk(rowOwner)}
                  >
                    <td>
                      <span className="sd-label">{t.label || t.kind}</span>
                      <span className="sd-acct-subcode">{t.kind}</span>
                    </td>
                    <td>
                      <div className="sd-agent-identity">
                        {rowOwner && (
                          <AgentGlyph
                            agentId={rowOwner}
                            agents={agents}
                            state={deriveAvatarStateForAgent(
                              rowOwner,
                              workItems,
                              shifts,
                              activePauses,
                              agents,
                            )}
                            size={22}
                            showOrbit={false}
                          />
                        )}
                        <span>{humanActorName(t.agent_id, agents)}</span>
                      </div>
                    </td>
                    <td className="sd-tabular">{humanCron(t.cron_expr)}</td>
                    <td className="sd-tabular">
                      {formatNsDateTime(t.due_at_ns)}
                      {rel && <span className="sd-muted-small"> · {rel}</span>}
                    </td>
                    <td>
                      <Status
                        tone={t.status === "active" ? "success" : "neutral"}
                        label={t.status === "active" ? "Active" : t.status}
                      />
                    </td>
                    <td data-align="right" onClick={(e) => e.stopPropagation()}>
                      {t.status === "active" && (
                        <Button
                          type="button"
                          size="compact"
                          emphasis="quiet"
                          tone="danger"
                          disabled={!connected || busyId === t.timer_id}
                          onClick={() => void handleCancelRoutine(t.timer_id, t.label || t.kind)}
                        >
                          {busyId === t.timer_id ? "Cancelling…" : "Cancel"}
                        </Button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
