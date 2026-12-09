import { useEffect, useState } from "react";
import { Badge, Button, Card, EmptyResult, Inline, Stack, Text } from "@openboa/yogurt";
import { CompanyWidgetView } from "../../connectors/CompanyWidgetView";
import { useCompany } from "../../state/companyStore";

export function AppsViewsTab() {
  const { data, openAppView, openCompanyWidget, openConnectApp, openRepoFilter } = useCompany();

  const companyViews = data.repoWidgets;
  const connectorViews = data.connectors.flatMap((conn) =>
    conn.views.map((view) => ({
      key: `${conn.name}:${view.view_id}`,
      connectorName: conn.name,
      ledgerAuthority: conn.ledger_authority,
      targetAccount: conn.target_binding?.account_label || "",
      viewId: view.view_id,
      title: view.title,
      layout: view.layout,
    })),
  );

  const [selectedPath, setSelectedPath] = useState<string | null>(
    companyViews[0]?.path ?? null,
  );

  useEffect(() => {
    if (companyViews.length === 0) {
      setSelectedPath(null);
      return;
    }
    if (!selectedPath || !companyViews.some((w) => w.path === selectedPath)) {
      setSelectedPath(companyViews[0].path);
    }
  }, [companyViews, selectedPath]);

  const activeWidget = companyViews.find((w) => w.path === selectedPath) ?? null;

  return (
    <div className="sd-system-wide" aria-label="Company app views">
      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">
            Plane 1 Company App Views ({companyViews.length})
          </span>
          <div className="sd-section-actions">
            <Button
              type="button"
              size="compact"
              emphasis="quiet"
              onClick={() => openRepoFilter("company/widgets/")}
            >
              Browse manifests
            </Button>
            <Button
              type="button"
              size="compact"
              emphasis="filled"
              onClick={openConnectApp}
            >
              Connect app
            </Button>
          </div>
        </div>

        {companyViews.length === 0 ? (
          <Card
            title="Author Company App Views in /repo/company/widgets/"
            description="Served and IAM-checked on Plane 1 via AppViewRegistry (/v1/admin/views)."
          >
            <Stack gap={10}>
              <Text variant="help">
                Commit declarative JSON view manifests under company/widgets/*.json combining
                core metrics, repository files, and connected read-through connector views.
              </Text>
              <Inline gap={8}>
                <Button
                  type="button"
                  size="compact"
                  emphasis="soft"
                  onClick={() => openRepoFilter("company/widgets/")}
                >
                  Open company/widgets/ in Repo
                </Button>
                <Button
                  type="button"
                  size="compact"
                  emphasis="quiet"
                  onClick={openConnectApp}
                >
                  Attach a connector
                </Button>
              </Inline>
            </Stack>
          </Card>
        ) : (
          <Stack gap={12}>
            <div className="sd-catalog-grid">
              {companyViews.map((view) => {
                const selected = view.path === activeWidget?.path;
                return (
                  <Button
                    key={view.path}
                    type="button"
                    emphasis="quiet"
                    className="sd-catalog-card"
                    data-selected={selected ? "true" : "false"}
                    aria-pressed={selected}
                    onClick={() => setSelectedPath(view.path)}
                  >
                    <Stack gap={4} className="sd-preset-card-body">
                      <Inline gap={6} align="center" wrap>
                        <span className="sd-label">{view.title}</span>
                        {view.parseError && (
                          <Badge tone="warning" dot={false}>
                            Parse issue
                          </Badge>
                        )}
                      </Inline>
                      <span className="sd-muted-small sd-mono">{view.path}</span>
                    </Stack>
                  </Button>
                );
              })}
            </div>

            {activeWidget && (
              <div className="sd-embedded-view-frame">
                <div className="sd-section-head">
                  <span className="sd-coord-cap">EMBEDDED VIEW PREVIEW</span>
                  <Button
                    type="button"
                    size="compact"
                    emphasis="quiet"
                    onClick={() => openCompanyWidget(activeWidget.path)}
                  >
                    Open standalone view
                  </Button>
                </div>
                <CompanyWidgetView widgetPath={activeWidget.path} embedded />
              </div>
            )}
          </Stack>
        )}
      </section>

      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">
            Connected App Read-Through Views ({connectorViews.length})
          </span>
        </div>

        {connectorViews.length === 0 ? (
          <EmptyResult empty="No connected external apps declare read-through views yet." />
        ) : (
          <div className="sd-catalog-grid">
            {connectorViews.map((entry) => (
              <Button
                key={entry.key}
                type="button"
                emphasis="quiet"
                className="sd-catalog-card"
                onClick={() => openAppView(entry.connectorName, entry.viewId)}
              >
                <Stack gap={6} className="sd-preset-card-body">
                  <Inline justify="between" gap={8} align="center" wrap>
                    <span className="sd-label">{entry.title}</span>
                    <Badge
                      tone={
                        entry.ledgerAuthority === "authoritative"
                          ? "danger"
                          : entry.ledgerAuthority === "simulated"
                            ? "warning"
                            : "neutral"
                      }
                      dot={false}
                    >
                      {entry.ledgerAuthority === "none"
                        ? entry.targetAccount || "non-ledger"
                        : `ledger:${entry.ledgerAuthority}`}
                    </Badge>
                  </Inline>
                  <span className="sd-muted-small sd-mono">
                    {entry.connectorName} · {entry.layout}
                  </span>
                </Stack>
              </Button>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
