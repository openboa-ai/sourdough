import { useEffect, useState } from "react";
import { List, ListRow, Progress, Status } from "@openboa/yogurt";
import type { AgentItem, ScorecardMetricsRow, TimerItem, WorkItem } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  formatCompactTokens,
  formatMinorAmount,
  formatNsDateTime,
  humanCron,
  humanWorkStatus,
} from "../../state/format";

export interface EmployeeOverviewTabProps {
  agent: AgentItem;
  agentWork: WorkItem[];
  agentTimers: TimerItem[];
  onOpenWorkDetail: (workId: string) => void;
}

function fmtPct(v: number | null | undefined): string {
  return typeof v === "number" ? `${Math.round(v * 100)}%` : "—";
}

export function EmployeeOverviewTab({
  agent,
  agentWork,
  agentTimers,
  onOpenWorkDetail,
}: EmployeeOverviewTabProps) {
  const { client, data } = useCompany();
  const [scorecard, setScorecard] = useState<ScorecardMetricsRow | null>(null);

  useEffect(() => {
    if (!client) return;
    let cancelled = false;
    void client
      .getScorecard(agent.agent_id, 7)
      .then((res) => {
        if (!cancelled) {
          setScorecard(res.by_agent[0] ?? res.company_totals ?? null);
        }
      })
      .catch(() => {
        if (!cancelled) setScorecard(null);
      });
    return () => {
      cancelled = true;
    };
  }, [client, agent.agent_id]);

  const budgetRow = data.overview?.budget_status?.by_agent?.find(
    (b) => b.agent_id === agent.agent_id,
  );
  const tokenPct =
    budgetRow && budgetRow.tokens_limit > 0
      ? Math.min(100, Math.round((budgetRow.tokens_used / budgetRow.tokens_limit) * 100))
      : 0;

  return (
    <>
      <section className="sd-card-block">
        <span className="sd-section-title">Standing mission</span>
        <p className="sd-md-para">{agent.mission || "No standing mission recorded."}</p>
      </section>

      {scorecard && (
        <section className="sd-card-block" aria-label="7-day employee scorecard">
          <span className="sd-section-title">7-Day Scorecard</span>
          <div className="sd-diag-grid" style={{ marginTop: 8 }}>
            <div className="sd-diag-tile">
              <span className="sd-coord-cap">Shift success</span>
              <span className="sd-telemetry-val sd-tabular">
                {fmtPct(scorecard.shift_success_rate)}
              </span>
              <span className="sd-muted-small sd-tabular">
                {scorecard.shifts_succeeded}/{scorecard.shifts_total} shifts · no-op{" "}
                {fmtPct(scorecard.noop_ratio)}
              </span>
            </div>
            <div className="sd-diag-tile">
              <span className="sd-coord-cap">First-pass review</span>
              <span className="sd-telemetry-val sd-tabular">
                {fmtPct(scorecard.first_pass_review_rate)}
              </span>
              <span className="sd-muted-small sd-tabular">
                {scorecard.works_completed} done · avg rounds {scorecard.avg_review_rounds ?? 0}
              </span>
            </div>
            <div className="sd-diag-tile">
              <span className="sd-coord-cap">Cache hit &amp; safety</span>
              <span className="sd-telemetry-val sd-tabular">
                {fmtPct(scorecard.cache_hit_ratio)}
              </span>
              <span className="sd-muted-small sd-tabular">
                {scorecard.policy_denials} denials · {scorecard.thrashing_count} thrashing
              </span>
            </div>
          </div>
          {budgetRow && (
            <div style={{ marginTop: 12, display: "flex", flexDirection: "column", gap: 6 }}>
              <div style={{ display: "flex", justifyContent: "space-between", gap: 8 }}>
                <span className="sd-muted-small">
                  Daily budget · {formatCompactTokens(budgetRow.tokens_used)} /{" "}
                  {formatCompactTokens(budgetRow.tokens_limit)} tokens
                </span>
                <span className="sd-muted-small sd-tabular">
                  {formatMinorAmount(budgetRow.usd_used_minor, "USD", 6)} /{" "}
                  {formatMinorAmount(budgetRow.usd_limit_minor, "USD", 6)}
                </span>
              </div>
              <Progress label="Employee daily token budget" value={tokenPct} max={100} />
            </div>
          )}
        </section>
      )}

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
