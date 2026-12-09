import { useMemo } from "react";
import { Tabs } from "@openboa/yogurt";
import type {
  CompanyReadinessReportDto,
  CompanyTabId,
  FleetLayoutMode,
  OperationalSignalListResponse,
} from "../api/types";
import { useCompany } from "../state/companyStore";
import { readinessQueryKey, signalsQueryKey, useCachedQueryData } from "../state/queryKeys";
import {
  CompanyEffectivenessView,
  countOperationalSignals,
} from "./company/CompanyEffectivenessView";
import {
  CompanyReadinessView,
  isValidLiveReadiness,
} from "./company/CompanyReadinessView";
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

  const liveReadinessData = useCachedQueryData<CompanyReadinessReportDto>(readinessQueryKey());
  const liveSignalsData = useCachedQueryData<OperationalSignalListResponse>(signalsQueryKey());

  const durableSignalCount = useMemo(() => {
    const items = liveSignalsData?.items;
    if (!Array.isArray(items)) return 0;
    return items.filter((s) => s.status === "open" || s.status === "acked").length;
  }, [liveSignalsData]);

  const alertCount = useMemo(
    () => countOperationalSignals(data) + durableSignalCount,
    [data, durableSignalCount],
  );
  const readiness = useMemo(() => computeCompanyReadiness(data), [data]);
  const readinessFailingCount = useMemo(() => {
    if (isValidLiveReadiness(liveReadinessData)) {
      return (liveReadinessData.checks ?? []).filter((c) => c.status === "failed").length;
    }
    return readiness.failingChecks.length;
  }, [liveReadinessData, readiness.failingChecks.length]);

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
              count: readinessFailingCount || undefined,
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
