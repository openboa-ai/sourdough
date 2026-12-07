import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { CompanyWidgetView } from "../external/CompanyWidgetView";
import { ConnectorAccessPanel } from "../external/ConnectorAccessPanel";
import { WidgetGridRenderer, type WidgetGridItem } from "../external/WidgetGridRenderer";
import { useCompany } from "../state/companyStore";
import { formatRelativeNs } from "../state/format";

export function ExternalAppWorkspace() {
  const {
    client,
    data,
    activeRoute,
    activeAppView,
    openConnectApp,
    openAppSettings,
    refreshAll,
    pushToast,
  } = useCompany();

  const [payloadsByKey, setPayloadsByKey] = useState<Record<string, ConnectorViewResponse>>({});
  const [errorsByKey, setErrorsByKey] = useState<Record<string, string>>({});
  const [loadingKeys, setLoadingKeys] = useState<Record<string, boolean>>({});
  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);
  const [pauseConfirmOpen, setPauseConfirmOpen] = useState(false);
  const reqSeqRef = useRef(0);

  const isCompanyWidget = activeRoute.kind === "company_widget";
  const connector = !isCompanyWidget
    ? (data.connectors.find((c) => c.name === activeAppView?.connectorName) ?? null)
    : null;

  const declaredViews = useMemo(() => connector?.views ?? [], [connector]);

  const connectorPauseScope = connector ? `connector:${connector.name}` : "";
  const isConnectorPaused = Boolean(
    connector && (data.status?.active_pauses ?? []).includes(connectorPauseScope),
  );

  const unknownOutbox = connector
    ? data.outbox.filter(
        (o) => o.connector_id === connector.connector_id && o.state === "outcome_unknown",
      )
    : [];

  const loadSingleView = useCallback(
    async (connectorName: string, viewId: string, refresh = false) => {
      if (!client) return;
      const key = `${connectorName}:${viewId}`;
      const seq = reqSeqRef.current;
      setLoadingKeys((prev) => ({ ...prev, [key]: true }));
      setErrorsByKey((prev) => {
        if (!(key in prev)) return prev;
        const copy = { ...prev };
        delete copy[key];
        return copy;
      });
      try {
        const res = await client.fetchConnectorView(connectorName, viewId, refresh);
        if (reqSeqRef.current !== seq) return;
        setPayloadsByKey((prev) => ({ ...prev, [key]: res }));
      } catch (err) {
        if (reqSeqRef.current !== seq) return;
        const msg = err instanceof Error ? err.message : "Could not load external view.";
        setErrorsByKey((prev) => ({ ...prev, [key]: msg }));
        if (refresh) pushToast(msg);
      } finally {
        if (reqSeqRef.current === seq) {
          setLoadingKeys((prev) => ({ ...prev, [key]: false }));
        }
      }
    },
    [client, pushToast],
  );

  const loadAllViews = useCallback(
    async (refresh = false) => {
      if (!connector || declaredViews.length === 0) return;
      await Promise.all(
        declaredViews.map((v) => loadSingleView(connector.name, v.view_id, refresh)),
      );
    },
    [connector, declaredViews, loadSingleView],
  );

  useEffect(() => {
    if (isCompanyWidget) return;
    reqSeqRef.current += 1;
    void loadAllViews(false);
    return () => {
      reqSeqRef.current += 1;
    };
  }, [isCompanyWidget, connector?.name, loadAllViews]);

  if (activeRoute.kind === "company_widget") {
    return <CompanyWidgetView widgetPath={activeRoute.widgetPath} />;
  }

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

  const handleResolveOutbox = async (outboxId: string, outcome: "succeeded" | "failed") => {
    if (!client) return;
    setReconcilingKey(outboxId);
    try {
      await client.resolveOutbox(outboxId, outcome, "Resolved from External App view");
      pushToast(`Marked external action ${outcome}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not resolve external action.");
    } finally {
      setReconcilingKey(null);
    }
  };

  const handleToggleConnectorPause = async () => {
    if (!client || !connector) return;
    try {
      if (isConnectorPaused) {
        await client.resumePause(connectorPauseScope);
        pushToast(`Resumed actions & streams for '${connector.name}'.`);
      } else {
        await client.engagePause(connectorPauseScope, "Board paused connector");
        pushToast(`Paused '${connector.name}' actions & streams.`);
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update connector pause state.");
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

  const anyLoading = declaredViews.some((v) => loadingKeys[`${connector.name}:${v.view_id}`]);
  const latestCachedNs = declaredViews.reduce((acc, v) => {
    const p = payloadsByKey[`${connector.name}:${v.view_id}`];
    return p && p.cached_at_ns > acc ? p.cached_at_ns : acc;
  }, 0);

  const gridItems: WidgetGridItem[] = declaredViews.map((v) => {
    const key = `${connector.name}:${v.view_id}`;
    return {
      id: key,
      title: v.title,
      layout: v.layout,
      connectorName: connector.name,
      view: payloadsByKey[key] ?? null,
      loading: Boolean(loadingKeys[key]),
      error: errorsByKey[key] ?? null,
      onRefresh: () => void loadSingleView(connector.name, v.view_id, true),
    };
  });

  return (
    <div className="sd-stage-inner">
      <Stack gap={16}>
        <Inline justify="between" align="center" gap={12} wrap>
          <Inline gap={8} align="center" wrap>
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
            {connector.inbound_mode === "stream" && (
              <Badge
                tone={connector.stream_status === "connected" ? "success" : "warning"}
                dot
              >
                Stream: {connector.stream_status ?? "starting"}
              </Badge>
            )}
            {connector.auth_kind !== "none" && (
              <Badge tone={connector.secret_present ? "success" : "warning"} dot={false}>
                {connector.secret_present ? "Secret stored" : "Secret missing"}
              </Badge>
            )}
            {isConnectorPaused && (
              <Badge tone="danger" dot={false}>
                Paused
              </Badge>
            )}
            <Text variant="help">
              {connector.adapter_type} · {declaredViews.length} view
              {declaredViews.length === 1 ? "" : "s"}
              {latestCachedNs > 0 ? ` · Synced ${formatRelativeNs(latestCachedNs)}` : ""}
            </Text>
          </Inline>

          <Inline gap={8}>
            <Button
              size="compact"
              emphasis="quiet"
              onClick={() => openAppSettings(connector.name)}
            >
              Settings
            </Button>
            <Button
              size="compact"
              emphasis={isConnectorPaused ? "filled" : "quiet"}
              tone={isConnectorPaused ? "brand" : "danger"}
              onClick={() => setPauseConfirmOpen(true)}
            >
              {isConnectorPaused ? "Resume connector" : "Pause connector"}
            </Button>
            {declaredViews.length > 0 && (
              <Button
                size="compact"
                emphasis="soft"
                pending={anyLoading}
                onClick={() => void loadAllViews(true)}
              >
                Refresh views
              </Button>
            )}
          </Inline>
        </Inline>

        {unknownOutbox.map((ob) => (
          <Notice
            key={ob.outbox_id}
            tone="warning"
            title={`Unconfirmed action: ${ob.action_name}`}
            action={
              <Inline gap={6}>
                <Button
                  size="compact"
                  emphasis="quiet"
                  disabled={reconcilingKey === ob.outbox_id}
                  onClick={() => void handleResolveOutbox(ob.outbox_id, "failed")}
                >
                  Mark failed
                </Button>
                <Button
                  size="compact"
                  emphasis="soft"
                  disabled={reconcilingKey === ob.outbox_id}
                  onClick={() => void handleResolveOutbox(ob.outbox_id, "succeeded")}
                >
                  Mark succeeded
                </Button>
                <Button
                  size="compact"
                  emphasis="filled"
                  tone="brand"
                  pending={reconcilingKey === ob.idempotency_key}
                  onClick={() => void handleReconcile(ob.idempotency_key)}
                >
                  Reconcile
                </Button>
              </Inline>
            }
          >
            Outbox record {ob.outbox_id} ({ob.idempotency_key}) timed out before confirmation.
          </Notice>
        ))}

        {gridItems.length > 0 ? (
          <WidgetGridRenderer items={gridItems} />
        ) : (
          <Card title={connector.name} description="Connector active">
            <Text variant="help">
              This connector exposes {(connector.actions ?? []).length} governed action(s) and
              declares no read-through dashboard views.
            </Text>
          </Card>
        )}

        <ConnectorAccessPanel connector={connector} />
      </Stack>

      <ConsequenceConfirmDialog
        open={pauseConfirmOpen}
        onOpenChange={setPauseConfirmOpen}
        title={isConnectorPaused ? `Resume "${connector.name}"?` : `Pause "${connector.name}"?`}
        whatChanges={
          isConnectorPaused
            ? `Restores outbound actions and inbound event streams for '${connector.name}'.`
            : `Immediately blocks outbound actions and inbound webhooks/streams on '${connector.name}'.`
        }
        whatStaysUntouched="All other connectors, /repo history, and Corporate Finance ledger entries remain untouched."
        confirmLabel={isConnectorPaused ? "Resume connector" : "Pause connector"}
        tone={isConnectorPaused ? "brand" : "danger"}
        onConfirm={handleToggleConnectorPause}
      />
    </div>
  );
}
