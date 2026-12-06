import type { AgentItem, ShiftItem, WorkItem } from "../../api/types";
import {
  hasBoardOpenElicitation,
  humanActorName,
  humanWorkHealth,
  isBoardEscalatedWork,
  normalizeAgentId,
} from "../../state/format";
import { deriveAvatarStateForAgent } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { StatusDot } from "../../ui/StatusDot";

export interface KanbanColumn {
  id: string;
  label: string;
  items: WorkItem[];
}

export interface WorkBoardViewProps {
  columns: KanbanColumn[];
  agents: AgentItem[];
  allWork: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
  onOpenWorkDetail: (workId: string) => void;
}

export function WorkBoardView({
  columns,
  agents,
  allWork,
  shifts,
  activePauses,
  onOpenWorkDetail,
}: WorkBoardViewProps) {
  return (
    <div className="sd-kanban-grid">
      {columns.map((col) => (
        <section key={col.id} className="sd-kanban-col">
          <header className="sd-kanban-col-head">
            <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
              {col.id === "decision" && col.items.length > 0 && (
                <span className="sd-signal-pip" aria-hidden="true" />
              )}
              <span>{col.label}</span>
            </span>
            <span className="sd-utab-count sd-tabular">{col.items.length}</span>
          </header>
          {col.items.map((item) => {
            const ownerId = normalizeAgentId(item.assignee_id);
            const health = humanWorkHealth(item.health);
            const escalated = isBoardEscalatedWork(item, agents) || hasBoardOpenElicitation(item);
            return (
              <button
                key={item.work_id}
                type="button"
                className="sd-kanban-card"
                onClick={() => onOpenWorkDetail(item.work_id)}
              >
                <div className="sd-attention-top">
                  <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                    {escalated && <span className="sd-signal-pip" aria-hidden="true" />}
                    <span className="sd-prio-tag" data-p={item.priority}>
                      P{item.priority}
                    </span>
                  </span>
                  {health && <StatusDot tone={health.tone} label={health.label} />}
                </div>
                <span className="sd-label">{item.title}</span>
                <div className="sd-attention-top">
                  <span className="sd-muted-small">
                    {humanActorName(item.assignee_id, agents)}
                  </span>
                  {ownerId && (
                    <AgentGlyph
                      agentId={ownerId}
                      agents={agents}
                      state={deriveAvatarStateForAgent(
                        ownerId,
                        allWork,
                        shifts,
                        activePauses,
                        agents,
                      )}
                      size={22}
                      showOrbit={false}
                    />
                  )}
                </div>
              </button>
            );
          })}
        </section>
      ))}
    </div>
  );
}
