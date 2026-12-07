import { List, ListRow, Status } from "@openboa/yogurt";
import type { AgentItem, TimerItem, WorkItem } from "../../api/types";
import { formatNsDateTime, humanCron, humanWorkStatus } from "../../state/format";

export interface EmployeeOverviewTabProps {
  agent: AgentItem;
  agentWork: WorkItem[];
  agentTimers: TimerItem[];
  onOpenWorkDetail: (workId: string) => void;
}

export function EmployeeOverviewTab({
  agent,
  agentWork,
  agentTimers,
  onOpenWorkDetail,
}: EmployeeOverviewTabProps) {
  return (
    <>
      <section className="sd-card-block">
        <span className="sd-section-title">Standing mission</span>
        <p className="sd-md-para">{agent.mission || "No standing mission recorded."}</p>
      </section>

      <section className="sd-card-block">
        <span className="sd-section-title">Assigned work ({agentWork.length})</span>
        {agentWork.length === 0 ? (
          <span className="sd-muted-small">No assigned work items.</span>
        ) : (
          <List label="Assigned work">
            {agentWork.map((w) => {
              const wst = humanWorkStatus(w.status);
              return (
                <ListRow
                  key={w.work_id}
                  title={w.title}
                  onActivate={() => onOpenWorkDetail(w.work_id)}
                  trailing={<Status tone={wst.tone} label={wst.label} />}
                />
              );
            })}
          </List>
        )}
      </section>

      {agentTimers.length > 0 && (
        <section className="sd-card-block">
          <span className="sd-section-title">Scheduled routines ({agentTimers.length})</span>
          <List label="Scheduled routines">
            {agentTimers.map((t) => (
              <ListRow
                key={t.timer_id}
                title={t.label || t.kind}
                description={humanCron(t.cron_expr)}
                trailing={
                  <span className="sd-muted-small sd-tabular">{formatNsDateTime(t.due_at_ns)}</span>
                }
              />
            ))}
          </List>
        </section>
      )}
    </>
  );
}
