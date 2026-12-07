import { Badge, Button, Status } from "@openboa/yogurt";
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
              <Button
                key={item.work_id}
                type="button"
                emphasis="quiet"
                className="sd-kanban-card"
                onClick={() => onOpenWorkDetail(item.work_id)}
              >
                <div className="sd-attention-top">
                  <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                    {escalated && <span className="sd-signal-pip" aria-hidden="true" />}
                    <Badge tone={item.priority === 1 ? "danger" : "neutral"} dot={false}>
                      P{item.priority}
                    </Badge>
                  </span>
                  {health && <Status tone={health.tone} label={health.label} />}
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
              </Button>
            );
          })}
        </section>
      ))}
    </div>
  );
}
