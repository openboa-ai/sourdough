import { useMemo } from "react";
import { Tabs } from "@openboa/yogurt";
import type { CompanyTabId, FleetLayoutMode } from "../api/types";
import { useCompany } from "../state/companyStore";
import {
  CompanyEffectivenessView,
  countOperationalSignals,
} from "./company/CompanyEffectivenessView";
import { CompanyReadinessView } from "./company/CompanyReadinessView";
import { LivingFleetWorkspace } from "./company/LivingFleetWorkspace";
import { computeCompanyReadiness } from "./company/readinessModel";

export function CompanyWorkspace({
  initialTab = "desks",
  initialMode,
}: {
  initialTab?: CompanyTabId;
  initialMode?: FleetLayoutMode;
}) {
  const { data, activeRoute, replaceRoute } = useCompany();
  const tab: CompanyTabId =
    activeRoute.kind === "company" ? (activeRoute.tab ?? initialTab) : initialTab;
  const mode: FleetLayoutMode | undefined =
    activeRoute.kind === "company" ? (activeRoute.mode ?? initialMode) : initialMode;

  const alertCount = useMemo(() => countOperationalSignals(data), [data]);
  const readiness = useMemo(() => computeCompanyReadiness(data), [data]);

  const handleTabChange = (next: CompanyTabId) => {
    replaceRoute({ kind: "company", tab: next, mode });
  };

  return (
    <div className="sd-company-workspace">
      <div className="sd-toolbar">
        <Tabs
          label="Company sections"
          presentation="pill"
          value={tab}
          onValueChange={(next) => handleTabChange(next as CompanyTabId)}
          items={[
            { id: "desks", label: "Desks" },
            { id: "effectiveness", label: "Effectiveness", count: alertCount || undefined },
            {
              id: "readiness",
              label: "Readiness",
              count: readiness.failingChecks.length || undefined,
            },
          ]}
        />
      </div>

      {tab === "desks" && <LivingFleetWorkspace initialMode={mode} />}
      {tab === "effectiveness" && <CompanyEffectivenessView />}
      {tab === "readiness" && <CompanyReadinessView />}
    </div>
  );
}
