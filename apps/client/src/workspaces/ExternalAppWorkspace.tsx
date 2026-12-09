import { Badge, Button, Card, EmptyResult, Inline, Notice, Stack, Text } from "@openboa/yogurt";
import { QueryClientContext, useQueries } from "@tanstack/react-query";
import { useContext, useMemo, useState } from "react";
import type { ConnectorItem, OutboxItem } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { CompanyWidgetView } from "../connectors/CompanyWidgetView";
import { ConnectorAccessPanel } from "../connectors/ConnectorAccessPanel";
import { type WidgetGridItem, WidgetGridRenderer } from "../connectors/WidgetGridRenderer";
import { useCompany } from "../state/companyStore";
import { formatRelativeNs } from "../state/format";
import { CONNECTOR_VIEW_QUERY_ROOT, createSourdoughQueryClient } from "../state/queryKeys";

type PendingOutboxResolution = {
  outboxId: string;
  actionName: string;
  idempotencyKey: string;
  outcome: "succeeded" | "failed";
};

function connectorViewQueryKey(
  baseUrl: string,
  instanceId: string,
  connectorName: string,
  viewId: string,
) {
  return [...CONNECTOR_VIEW_QUERY_ROOT, baseUrl, instanceId, connectorName, viewId] as const;
}

function queryErrorMessage(error: unknown): string | null {
  if (!error) return null;
  return error instanceof Error ? error.message : "Could not load external view.";
}

function ledgerAuthorityBadge(
  connector: ConnectorItem,
  targetAccount: string,
): {
  tone: "danger" | "warning" | "neutral";
  label: string;
} {
  const tone =
    connector.ledger_authority === "authoritative"
      ? "danger"
      : connector.ledger_authority === "simulated"
        ? "warning"
        : "neutral";
  const label =
    connector.ledger_authority === "none"
      ? targetAccount || "non-ledger"
      : `ledger:${connector.ledger_authority}`;
  return { tone, label };
}

function SecondaryConnectorBadge({
  connector,
  isConnectorPaused,
}: {
  connector: ConnectorItem;
  isConnectorPaused: boolean;
}) {
  // Keep header badge density <= 2 (operating boundary badge + at most one operational badge).
  if (isConnectorPaused) {
    return (
      <Badge tone="danger" dot={false}>
        Paused
      </Badge>
    );
  }
  if (connector.auth_kind !== "none" && !connector.secret_present) {
    return (
      <Badge tone="warning" dot={false}>
        Secret missing
      </Badge>
    );
  }
  if (connector.inbound_mode === "stream") {
    return (
      <Badge tone={connector.stream_status === "connected" ? "success" : "warning"} dot>
        Stream: {connector.stream_status ?? "starting"}
      </Badge>
    );
  }
  return null;
}

function buildConnectorMetaParts(
  connector: ConnectorItem,
  targetAccount: string,
  viewCount: number,
  latestCachedNs: number,
): string[] {
  const metaParts: string[] = [
    connector.adapter_type,
    ...(targetAccount ? [targetAccount] : []),
    `${viewCount} view${viewCount === 1 ? "" : "s"}`,
  ];
  if (connector.auth_kind !== "none" && connector.secret_present) {
    metaParts.push("secret stored");
  }
  if (latestCachedNs > 0) {
    metaParts.push(`synced ${formatRelativeNs(latestCachedNs)}`);
  }
  return metaParts;
}

function ExternalAppHeader({
  connector,
  isConnectorPaused,
  offline,
  viewCount,
  anyLoading,
  latestCachedNs,
  onOpenSettings,
  onRequestPauseToggle,
  onRefreshAllViews,
}: {
  connector: ConnectorItem;
  isConnectorPaused: boolean;
  offline: boolean;
  viewCount: number;
  anyLoading: boolean;
  latestCachedNs: number;
  onOpenSettings: () => void;
  onRequestPauseToggle: () => void;
  onRefreshAllViews: () => void;
}) {
  const targetAccount = connector.target_binding?.account_label?.trim() || "";
  const ledgerBadge = ledgerAuthorityBadge(connector, targetAccount);
  const metaParts = buildConnectorMetaParts(connector, targetAccount, viewCount, latestCachedNs);

  return (
    <Inline justify="between" align="center" gap={12} wrap>
      <Inline gap={8} align="center" wrap>
        <Badge tone={ledgerBadge.tone} dot={false}>
          {ledgerBadge.label}
        </Badge>
        <SecondaryConnectorBadge connector={connector} isConnectorPaused={isConnectorPaused} />
        <Text variant="help">{metaParts.join(" · ")}</Text>
      </Inline>

      <Inline gap={8}>
        <Button size="compact" emphasis="quiet" onClick={onOpenSettings}>
          Settings
        </Button>
        <Button
          size="compact"
          emphasis={isConnectorPaused ? "filled" : "quiet"}
          tone={isConnectorPaused ? "brand" : "danger"}
          disabled={offline}
          onClick={onRequestPauseToggle}
        >
          {isConnectorPaused ? "Resume connector" : "Pause connector"}
        </Button>
        {viewCount > 0 && (
          <Button
            size="compact"
            emphasis="soft"
            disabled={offline}
            pending={anyLoading}
            onClick={onRefreshAllViews}
          >
            Refresh views
          </Button>
        )}
      </Inline>
    </Inline>
  );
}

function UnknownOutboxNotices({
  items,
  offline,
  reconcilingKey,
  onRequestResolve,
  onReconcile,
}: {
  items: readonly OutboxItem[];
  offline: boolean;
  reconcilingKey: string | null;
  onRequestResolve: (pending: PendingOutboxResolution) => void;
  onReconcile: (idempotencyKey: string) => void;
}) {
  return (
    <>
      {items.map((ob) => (
        <Notice
          key={ob.outbox_id}
          tone="warning"
          title={`Unconfirmed action: ${ob.action_name}`}
          action={
            <Inline gap={6}>
              <Button
                size="compact"
                emphasis="quiet"
                tone="danger"
                disabled={offline || reconcilingKey === ob.outbox_id}
                onClick={() =>
                  onRequestResolve({
                    outboxId: ob.outbox_id,
                    actionName: ob.action_name,
                    idempotencyKey: ob.idempotency_key,
                    outcome: "failed",
                  })
                }
              >
                Mark failed
              </Button>
              <Button
                size="compact"
                emphasis="soft"
                disabled={offline || reconcilingKey === ob.outbox_id}
                onClick={() =>
                  onRequestResolve({
                    outboxId: ob.outbox_id,
                    actionName: ob.action_name,
                    idempotencyKey: ob.idempotency_key,
                    outcome: "succeeded",
                  })
                }
              >
                Mark succeeded
              </Button>
              <Button
                size="compact"
                emphasis="filled"
                tone="brand"
                disabled={offline}
                pending={reconcilingKey === ob.idempotency_key}
                onClick={() => onReconcile(ob.idempotency_key)}
              >
                Reconcile
              </Button>
            </Inline>
          }
        >
          Outbox record {ob.outbox_id} ({ob.idempotency_key}) timed out before confirmation.
        </Notice>
      ))}
    </>
  );
}

function ExternalAppDialogs({
  connectorName,
  isConnectorPaused,
  pauseConfirmOpen,
  onPauseConfirmOpenChange,
  onConfirmPauseToggle,
  pendingOutboxResolution,
  onClearOutboxResolution,
  onConfirmOutboxResolution,
}: {
  connectorName: string;
  isConnectorPaused: boolean;
  pauseConfirmOpen: boolean;
  onPauseConfirmOpenChange: (open: boolean) => void;
  onConfirmPauseToggle: () => Promise<void>;
  pendingOutboxResolution: PendingOutboxResolution | null;
  onClearOutboxResolution: () => void;
  onConfirmOutboxResolution: () => Promise<void>;
}) {
  return (
    <>
      <ConsequenceConfirmDialog
        open={pauseConfirmOpen}
        onOpenChange={onPauseConfirmOpenChange}
        title={isConnectorPaused ? `Resume "${connectorName}"?` : `Pause "${connectorName}"?`}
        whatChanges={
          isConnectorPaused
            ? `Restores outbound actions and inbound event streams for '${connectorName}'.`
            : `Immediately blocks outbound actions and inbound webhooks/streams on '${connectorName}'.`
        }
        whatStaysUntouched="All other connectors, /repo history, and Corporate Finance ledger entries remain untouched."
        confirmLabel={isConnectorPaused ? "Resume connector" : "Pause connector"}
        tone={isConnectorPaused ? "brand" : "danger"}
        onConfirm={onConfirmPauseToggle}
      />

      {pendingOutboxResolution && (
        <ConsequenceConfirmDialog
          open={Boolean(pendingOutboxResolution)}
          onOpenChange={(open) => {
            if (!open) onClearOutboxResolution();
          }}
          title={`Manually mark "${pendingOutboxResolution.actionName}" as ${pendingOutboxResolution.outcome}?`}
          whatChanges={`Force-transitions outbox record '${pendingOutboxResolution.outboxId}' (${pendingOutboxResolution.idempotencyKey}) to '${pendingOutboxResolution.outcome}' without upstream confirmation.`}
          whatStaysUntouched="Upstream remote state is NOT modified; audit logs record this manual Board override."
          confirmLabel={`Mark ${pendingOutboxResolution.outcome}`}
          tone="danger"
          requireHold
          onConfirm={onConfirmOutboxResolution}
        />
      )}
    </>
  );
}

export function ExternalAppWorkspace() {
  const {
    connected,
    baseUrl,
    client,
    data,
    activeRoute,
    activeAppView,
    openConnectApp,
    openAppSettings,
    refreshAll,
    pushToast,
  } = useCompany();

  const contextQueryClient = useContext(QueryClientContext);
  const [fallbackQueryClient] = useState(() => contextQueryClient ?? createSourdoughQueryClient());
  const queryClient = contextQueryClient ?? fallbackQueryClient;

  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);
  const [pauseConfirmOpen, setPauseConfirmOpen] = useState(false);
  const [pendingOutboxResolution, setPendingOutboxResolution] =
    useState<PendingOutboxResolution | null>(null);

  const offline = !connected || !client;
  const instanceId = data.status?.instance_id ?? "";
  const isCompanyWidget = activeRoute.kind === "company_widget";
  const connector = !isCompanyWidget
    ? (data.connectors.find((c) => c.name === activeAppView?.connectorName) ?? null)
    : null;
  const declaredViews = useMemo(() => connector?.views ?? [], [connector]);

  const viewQueries = useQueries(
    {
      queries:
        !isCompanyWidget && client && connector
          ? declaredViews.map((v) => ({
              queryKey: connectorViewQueryKey(baseUrl, instanceId, connector.name, v.view_id),
              staleTime: 0,
              queryFn: ({ signal }: { signal: AbortSignal }) =>
                client.fetchConnectorView(connector.name, v.view_id, false, { signal }),
            }))
          : [],
    },
    queryClient,
  );

  if (activeRoute.kind === "company_widget") {
    return <CompanyWidgetView widgetPath={activeRoute.widgetPath} />;
  }

  if (!connector) {
    return (
      <div className="sd-stage-inner">
        <Card title="External app not connected">
          <Stack gap={12}>
            <EmptyResult empty="Select a connected app under Apps or attach a new service." />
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

  const connectorPauseScope = `connector:${connector.name}`;
  const isConnectorPaused = (data.status?.active_pauses ?? []).includes(connectorPauseScope);
  const unknownOutbox = data.outbox.filter(
    (o) => o.connector_id === connector.connector_id && o.state === "outcome_unknown",
  );

  const refreshSingleView = async (connectorName: string, viewId: string) => {
    if (!client) return;
    const queryKey = connectorViewQueryKey(baseUrl, instanceId, connectorName, viewId);
    try {
      await queryClient.cancelQueries({ queryKey });
      await queryClient.fetchQuery({
        queryKey,
        queryFn: ({ signal }) => client.fetchConnectorView(connectorName, viewId, true, { signal }),
        staleTime: 0,
      });
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not load external view.");
    }
  };

  const refreshAllViews = async () => {
    if (declaredViews.length === 0) return;
    await Promise.all(declaredViews.map((v) => refreshSingleView(connector.name, v.view_id)));
  };

  const handleReconcile = async (idempotencyKey: string) => {
    if (!client || !connected) return;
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

  const handleResolveOutboxConfirmed = async () => {
    if (!client || !connected || !pendingOutboxResolution) return;
    const { outboxId, outcome } = pendingOutboxResolution;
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
    if (!client || !connected) return;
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

  const anyLoading = viewQueries.some((q) => q.isFetching);
  const latestCachedNs = viewQueries.reduce((acc, q) => {
    const cachedAt = q.data?.cached_at_ns ?? 0;
    return Math.max(cachedAt, acc);
  }, 0);

  const gridItems: WidgetGridItem[] = declaredViews.map((v, idx) => {
    const q = viewQueries[idx];
    return {
      id: `${connector.name}:${v.view_id}`,
      title: v.title,
      layout: v.layout,
      connectorName: connector.name,
      view: q?.data ?? null,
      loading: Boolean(q?.isFetching),
      error: queryErrorMessage(q?.error),
      onRefresh: () => void refreshSingleView(connector.name, v.view_id),
    };
  });

  return (
    <div className="sd-stage-inner">
      <Stack gap={16}>
        <ExternalAppHeader
          connector={connector}
          isConnectorPaused={isConnectorPaused}
          offline={offline}
          viewCount={declaredViews.length}
          anyLoading={anyLoading}
          latestCachedNs={latestCachedNs}
          onOpenSettings={() => openAppSettings(connector.name)}
          onRequestPauseToggle={() => setPauseConfirmOpen(true)}
          onRefreshAllViews={() => void refreshAllViews()}
        />

        <UnknownOutboxNotices
          items={unknownOutbox}
          offline={offline}
          reconcilingKey={reconcilingKey}
          onRequestResolve={setPendingOutboxResolution}
          onReconcile={(key) => void handleReconcile(key)}
        />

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

      <ExternalAppDialogs
        connectorName={connector.name}
        isConnectorPaused={isConnectorPaused}
        pauseConfirmOpen={pauseConfirmOpen}
        onPauseConfirmOpenChange={setPauseConfirmOpen}
        onConfirmPauseToggle={handleToggleConnectorPause}
        pendingOutboxResolution={pendingOutboxResolution}
        onClearOutboxResolution={() => setPendingOutboxResolution(null)}
        onConfirmOutboxResolution={handleResolveOutboxConfirmed}
      />
    </div>
  );
}
