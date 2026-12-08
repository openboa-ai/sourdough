import { Tabs } from "@openboa/yogurt";
import type { AppsTabId } from "../api/types";
import { useCompany } from "../state/companyStore";
import { AppsConnectorsTab } from "./apps/AppsConnectorsTab";
import { AppsOutboxTab } from "./apps/AppsOutboxTab";
import { AppsViewsTab } from "./apps/AppsViewsTab";

export function AppsWorkspace({ initialTab = "views" }: { initialTab?: AppsTabId }) {
  const { data, activeRoute, replaceRoute } = useCompany();
  const tab: AppsTabId = activeRoute.kind === "apps" ? (activeRoute.tab ?? initialTab) : initialTab;

  const unknownOutboxCount = data.outbox.filter((o) => o.state === "outcome_unknown").length;

  const handleTabChange = (next: AppsTabId) => {
    replaceRoute({ kind: "apps", tab: next });
  };

  return (
    <div className="sd-system-shell">
      <div className="sd-stage-inner" aria-label="Apps workspace">
        <div className="sd-page-header">
          <div className="sd-page-header-copy">
            <h1 className="sd-page-headline">Apps</h1>
            <span className="sd-coord-cap">
              {data.repoWidgets.length} COMPANY VIEW{data.repoWidgets.length === 1 ? "" : "S"} ·{" "}
              {data.connectors.length} CONNECTOR{data.connectors.length === 1 ? "" : "S"}
            </span>
          </div>

          <Tabs
            label="Apps workspace sections"
            presentation="pill"
            value={tab}
            onValueChange={(next) => handleTabChange(next as AppsTabId)}
            items={[
              { id: "views", label: "Views", count: data.repoWidgets.length || undefined },
              { id: "connectors", label: "Connectors", count: data.connectors.length || undefined },
              {
                id: "outbox",
                label: "Outbox & Streams",
                count: unknownOutboxCount || undefined,
              },
            ]}
          />
        </div>

        {tab === "views" && <AppsViewsTab />}
        {tab === "connectors" && <AppsConnectorsTab />}
        {tab === "outbox" && <AppsOutboxTab />}
      </div>
    </div>
  );
}
