import { useCallback, useEffect, useState } from "react";
import {
  Badge,
  Button,
  Card,
  EmptyResult,
  Inline,
  Notice,
  Stack,
  Text,
} from "@openboa/yogurt";
import type { ConnectorViewResponse } from "../api/types";
import { ViewBlockRenderer } from "../external/ViewBlockRenderer";
import { useCompany } from "../state/companyStore";
import { formatRelativeNs } from "../state/format";

export function ExternalAppWorkspace() {
  const { client, data, activeAppView, openConnectApp, refreshAll, pushToast } = useCompany();

  const [viewPayload, setViewPayload] = useState<ConnectorViewResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);

  const connector = data.connectors.find((c) => c.name === activeAppView?.connectorName) ?? null;
  const viewSpec =
    connector?.views.find((v) => v.view_id === activeAppView?.viewId) ??
    connector?.views[0] ??
    null;

  const unknownOutbox = connector
    ? data.outbox.filter(
        (o) => o.connector_id === connector.connector_id && o.state === "outcome_unknown",
      )
    : [];

  const loadView = useCallback(
    async (refresh = false) => {
      if (!client || !connector || !viewSpec) {
        setViewPayload(null);
        return;
      }
      setLoading(true);
      try {
        const res = await client.fetchConnectorView(connector.name, viewSpec.view_id, refresh);
        setViewPayload(res);
      } catch (err) {
        pushToast(err instanceof Error ? err.message : "Could not load external view.");
      } finally {
        setLoading(false);
      }
    },
    [client, connector, viewSpec, pushToast],
  );

  useEffect(() => {
    void loadView(false);
  }, [loadView]);

  const handleReconcile = async (idempotencyKey: string) => {
    if (!client || !connector) return;
    setReconcilingKey(idempotencyKey);
    try {
      const res = await client.reconcileConnector(connector.name, idempotencyKey);
      pushToast(`Reconciled ${connector.name}: ${res.outcome.replace(/_/g, " ")}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Reconciliation failed.");
    } finally {
      setReconcilingKey(null);
    }
  };

  if (!connector) {
    return (
      <div className="sd-stage-inner">
        <Card title="External app not connected">
          <Stack gap={12}>
            <EmptyResult empty="Select a connected app in the sidebar or attach a new service." />
            <Inline>
              <Button emphasis="filled" tone="brand" onClick={openConnectApp}>
                Connect app
              </Button>
            </Inline>
          </Stack>
        </Card>
      </div>
    );
  }

  return (
    <div className="sd-stage-inner">
      <Stack gap={16}>
        <Inline justify="between" align="center" gap={12} wrap>
          <Inline gap={8} align="center">
            <Badge
              tone={
                connector.environment === "live"
                  ? "danger"
                  : connector.environment === "test"
                    ? "warning"
                    : "neutral"
              }
              dot={false}
            >
              {connector.environment}
            </Badge>
            <Text variant="help">
              {connector.adapter_type} ·{" "}
              {viewPayload
                ? `Synced ${formatRelativeNs(viewPayload.cached_at_ns)}`
                : "Read-through surface"}
            </Text>
          </Inline>

          {viewSpec && (
            <Button
              size="compact"
              emphasis="soft"
              pending={loading}
              onClick={() => void loadView(true)}
            >
              Refresh view
            </Button>
          )}
        </Inline>

        {unknownOutbox.map((ob) => (
          <Notice
            key={ob.outbox_id}
            tone="warning"
            title={`Unconfirmed action: ${ob.action_name}`}
            action={
              <Button
                size="compact"
                emphasis="filled"
                tone="brand"
                pending={reconcilingKey === ob.idempotency_key}
                onClick={() => void handleReconcile(ob.idempotency_key)}
              >
                Reconcile status
              </Button>
            }
          >
            Reconciling checks the original request safely so the external action cannot run twice.
          </Notice>
        ))}

        {!viewSpec ? (
          <Card title={connector.name} description={`Adapter: ${connector.adapter_type}`}>
            <EmptyResult empty="This connected app exposes actions only and does not declare read-through views." />
          </Card>
        ) : viewPayload ? (
          <ViewBlockRenderer
            title={viewSpec.title}
            view={viewPayload}
            refreshing={loading}
            onRefresh={() => void loadView(true)}
          />
        ) : (
          <Card title={viewSpec.title}>
            <Text variant="help">{loading ? "Loading live data..." : "No data returned yet."}</Text>
          </Card>
        )}
      </Stack>
    </div>
  );
}
