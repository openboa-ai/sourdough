import type { AgentItem, TimerItem, WorkItem } from "../../api/types";
import { formatNsDateTime, humanCron, humanWorkStatus } from "../../state/format";
import { StatusDot } from "../../ui/StatusDot";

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
          <div className="sd-feed-list">
            {agentWork.map((w) => {
              const wst = humanWorkStatus(w.status);
              return (
                <button
                  key={w.work_id}
                  type="button"
                  className="sd-feed-row"
                  onClick={() => onOpenWorkDetail(w.work_id)}
                >
                  <div className="sd-feed-row-main">
                    <StatusDot tone={wst.tone} />
                    <span className="sd-label">{w.title}</span>
                  </div>
                  <StatusDot tone={wst.tone} label={wst.label} />
                </button>
              );
            })}
          </div>
        )}
      </section>

      {agentTimers.length > 0 && (
        <section className="sd-card-block">
          <span className="sd-section-title">Scheduled routines ({agentTimers.length})</span>
          <div className="sd-feed-list">
            {agentTimers.map((t) => (
              <div key={t.timer_id} className="sd-feed-row" style={{ cursor: "default" }}>
                <div className="sd-feed-row-main">
                  <span className="sd-label">{t.label || t.kind}</span>
                  <span className="sd-muted-small">{humanCron(t.cron_expr)}</span>
                </div>
                <span className="sd-muted-small sd-tabular">{formatNsDateTime(t.due_at_ns)}</span>
              </div>
            ))}
          </div>
        </section>
      )}
    </>
  );
}
