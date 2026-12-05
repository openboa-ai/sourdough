import { useMemo } from "react";
import { useCompany } from "../state/companyStore";
import { countBoardDecisions, isBoardEscalatedWork } from "../state/format";
import { BriefingsMilestonesPanel } from "./company/BriefingsMilestonesPanel";
import { ContinuityStrip } from "./company/ContinuityStrip";
import { DecisionsExceptionsPanel } from "./company/DecisionsExceptionsPanel";
import { LivingOrgCanvas } from "./company/LivingOrgCanvas";

export function CompanyWorkspace() {
  const { data } = useCompany();

  const runningAgentIds = useMemo(
    () => new Set(data.shifts.filter((s) => s.status === "running").map((s) => s.agent_id)),
    [data.shifts],
  );
  const pendingApprovals = useMemo(
    () => data.workItems.filter((w) => isBoardEscalatedWork(w, data.agents)),
    [data.workItems, data.agents],
  );
  const blockedWork = useMemo(
    () => data.workItems.filter((w) => w.status === "blocked"),
    [data.workItems],
  );
  const deadLetterItems = useMemo(
    () => data.inboxItems.filter((i) => i.state === "dead_letter"),
    [data.inboxItems],
  );
  const failedShifts = useMemo(
    () =>
      data.shifts
        .filter((s) => s.status === "failed" || s.status === "timed_out")
        .slice(0, 3),
    [data.shifts],
  );

  const totalDecisions = countBoardDecisions({
    workItems: data.workItems,
    agents: data.agents,
    outbox: data.outbox,
    repoBranches: data.repoBranches,
  });
  const totalExceptions = blockedWork.length + deadLetterItems.length + failedShifts.length;

  return (
    <div className="sd-stage-inner">
      <ContinuityStrip totalDecisions={totalDecisions} totalExceptions={totalExceptions} />

      <div className="sd-company-split">
        <LivingOrgCanvas
          runningAgentIds={runningAgentIds}
          pendingApprovalsCount={pendingApprovals.length}
          totalExceptions={totalExceptions}
        />

        <section
          className="sd-feed-stack sd-feed-column"
          aria-label="Exceptions, decisions, and executive briefings"
        >
          <DecisionsExceptionsPanel
            pendingApprovals={pendingApprovals}
            blockedWork={blockedWork}
            deadLetterItems={deadLetterItems}
            totalDecisions={totalDecisions}
            totalExceptions={totalExceptions}
          />

          <BriefingsMilestonesPanel
            runningAgentIds={runningAgentIds}
            pendingApprovals={pendingApprovals}
          />
        </section>
      </div>
    </div>
  );
}
