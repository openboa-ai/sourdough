import { Tabs } from "@openboa/yogurt";
import type { AppsTabId } from "../api/types";
import { useCompany } from "../state/companyStore";
import { AppsConnectorsTab } from "./apps/AppsConnectorsTab";
import { AppsOutboxTab } from "./apps/AppsOutboxTab";
import { AppsViewsTab } from "./apps/AppsViewsTab";

function isAppsTabId(value: string): value is AppsTabId {
  return value === "views" || value === "connectors" || value === "outbox";
}

function buildAppsTabItem(id: AppsTabId, label: string, count: number) {
  return count > 0 ? { id, label, count } : { id, label };
}

export function AppsWorkspace({ initialTab = "views" }: { initialTab?: AppsTabId }) {
  const { data, activeRoute, replaceRoute } = useCompany();
  const tab: AppsTabId = activeRoute.kind === "apps" ? (activeRoute.tab ?? initialTab) : initialTab;

  const unknownOutboxCount = data.outbox.filter((o) => o.state === "outcome_unknown").length;

  const handleTabChange = (next: string) => {
    if (!isAppsTabId(next)) return;
    replaceRoute({ kind: "apps", tab: next });
  };

  return (
    <div className="sd-system-shell">
      <section className="sd-stage-inner" aria-label="Apps workspace">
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
            onValueChange={handleTabChange}
            items={[
              buildAppsTabItem("views", "Views", data.repoWidgets.length),
              buildAppsTabItem("connectors", "Connectors", data.connectors.length),
              buildAppsTabItem("outbox", "Outbox & Streams", unknownOutboxCount),
            ]}
          />
        </div>

        {tab === "views" && <AppsViewsTab />}
        {tab === "connectors" && <AppsConnectorsTab />}
        {tab === "outbox" && <AppsOutboxTab />}
      </section>
    </div>
  );
}
