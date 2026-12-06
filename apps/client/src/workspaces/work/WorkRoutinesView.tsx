import { EmptyResult } from "@openboa/yogurt";
import type { AgentItem, ShiftItem, TimerItem, WorkItem } from "../../api/types";
import {
  formatFutureRelativeNs,
  formatNsDateTime,
  humanActorName,
  humanCron,
  normalizeAgentId,
} from "../../state/format";
import { deriveAvatarStateForAgent } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { StatusDot } from "../../ui/StatusDot";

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
  if (timers.length === 0) {
    return (
      <div style={{ padding: 28 }}>
        <EmptyResult empty="No scheduled routines configured yet." />
      </div>
    );
  }

  return (
    <div className="sd-table-scroll">
      <table className="sd-data-table">
        <thead>
          <tr>
            <th scope="col">Routine</th>
            <th scope="col">Owner</th>
            <th scope="col">Cadence</th>
            <th scope="col">Next Wake</th>
            <th scope="col">Status</th>
          </tr>
        </thead>
        <tbody>
          {timers.map((t) => {
            const ownerId = normalizeAgentId(t.agent_id);
            const rel = formatFutureRelativeNs(t.due_at_ns);
            return (
              <tr
                key={t.timer_id}
                data-clickable={ownerId ? "true" : undefined}
                onClick={() => ownerId && onOpenEmployeeDesk(ownerId)}
              >
                <td>
                  <span className="sd-label">{t.label || t.kind}</span>
                  <span className="sd-acct-subcode">{t.kind}</span>
                </td>
                <td>
                  <div className="sd-agent-identity">
                    {ownerId && (
                      <AgentGlyph
                        agentId={ownerId}
                        agents={agents}
                        state={deriveAvatarStateForAgent(
                          ownerId,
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
                  <StatusDot
                    tone={t.status === "active" ? "success" : "neutral"}
                    label={t.status === "active" ? "Active" : t.status}
                  />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
