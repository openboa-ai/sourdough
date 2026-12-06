import { useMemo } from "react";
import { useCompany } from "../state/companyStore";
import { countBoardDecisions, isBoardEscalatedWork } from "../state/format";
import { CommandDock } from "../ui/CommandDock";
import { BriefingsMilestonesPanel } from "./company/BriefingsMilestonesPanel";
import { ContinuityStrip } from "./company/ContinuityStrip";
import { DecisionsExceptionsPanel } from "./company/DecisionsExceptionsPanel";
import { LivingOrgCanvas } from "./company/LivingOrgCanvas";

export function CompanyWorkspace() {
  const { data } = useCompany();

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
  const totalDecisions = useMemo(
    () =>
      countBoardDecisions({
        workItems: data.workItems,
        agents: data.agents,
        outbox: data.outbox,
        repoBranches: data.repoBranches,
      }),
    [data.workItems, data.agents, data.outbox, data.repoBranches],
  );
  const totalExceptions =
    data.overview?.exception_count ?? blockedWork.length + deadLetterItems.length;

  const openCommandPalette = () => {
    window.dispatchEvent(new Event("sourdough:open-palette"));
  };

  return (
    <div className="sd-desk-shell">
      <div className="sd-desk-scroll">
        <div className="sd-desk-inner">
          <ContinuityStrip totalExceptions={totalExceptions} />
          <LivingOrgCanvas />
          <DecisionsExceptionsPanel
            pendingApprovals={pendingApprovals}
            blockedWork={blockedWork}
            deadLetterItems={deadLetterItems}
            totalDecisions={totalDecisions}
            totalExceptions={totalExceptions}
          />
          <BriefingsMilestonesPanel />
        </div>
      </div>

      <footer className="sd-desk-footer">
        <CommandDock onOpenPalette={openCommandPalette} />
      </footer>
    </div>
  );
}
