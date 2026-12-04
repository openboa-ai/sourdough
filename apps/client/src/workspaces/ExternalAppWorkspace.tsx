import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Badge,
  Button,
  Card,
  EmptyResult,
  Inline,
  Notice,
  Stack,
  Surface,
  Text,
} from "@openboa/yogurt";
import type { ConnectorViewResponse } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { ViewBlockRenderer } from "../external/ViewBlockRenderer";
import { useCompany } from "../state/companyStore";
import { formatRelativeNs, humanActorName } from "../state/format";

export function ExternalAppWorkspace() {
  const { client, data, activeAppView, openConnectApp, refreshAll, pushToast } = useCompany();

  const [payloadsByKey, setPayloadsByKey] = useState<Record<string, ConnectorViewResponse>>({});
  const [loadingKey, setLoadingKey] = useState<string | null>(null);
  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);
  const [pauseConfirmOpen, setPauseConfirmOpen] = useState(false);
  const reqSeqRef = useRef(0);

  const connector = data.connectors.find((c) => c.name === activeAppView?.connectorName) ?? null;
  const viewSpec =
    connector?.views.find((v) => v.view_id === activeAppView?.viewId) ??
    connector?.views[0] ??
    null;

  const activeKey = connector && viewSpec ? `${connector.name}:${viewSpec.view_id}` : null;
  const viewPayload = activeKey ? payloadsByKey[activeKey] ?? null : null;
  const loading = activeKey !== null && loadingKey === activeKey;

  const connectorPauseScope = connector ? `connector:${connector.name}` : "";
  const isConnectorPaused = Boolean(
    connector && (data.status?.active_pauses ?? []).includes(connectorPauseScope),
  );

  const unknownOutbox = connector
    ? data.outbox.filter(
        (o) => o.connector_id === connector.connector_id && o.state === "outcome_unknown",
      )
    : [];

  // Employee access policy badges referencing this connector
  const grantedEmployees = useMemo(() => {
    if (!connector) return [];
    const prefix = `connector.${connector.name}`;
    const subjects = new Set<string>();
    for (const b of data.policyBindings) {
      if (b.binding_kind !== "grant") continue;
      if (
        b.statements.some(
          (s) =>
            s.effect === "allow" &&
            (s.action_pattern === "*" ||
              s.action_pattern === "connector.*" ||
              s.action_pattern.startsWith(prefix)),
        )
      ) {
        subjects.add(b.subject_id);
      }
    }
    return Array.from(subjects);
  }, [connector, data.policyBindings]);

  const loadView = useCallback(
    async (refresh = false) => {
      if (!client || !connector || !viewSpec || !activeKey) {
        return;
      }
      const seq = ++reqSeqRef.current;
      const targetConnectorName = connector.name;
      const targetViewId = viewSpec.view_id;
      const targetKey = activeKey;
      setLoadingKey(targetKey);
      try {
        const res = await client.fetchConnectorView(targetConnectorName, targetViewId, refresh);
        if (reqSeqRef.current !== seq) return;
        setPayloadsByKey((prev) => ({ ...prev, [targetKey]: res }));
      } catch (err) {
        if (reqSeqRef.current !== seq) return;
        pushToast(err instanceof Error ? err.message : "Could not load external view.");
      } finally {
        if (reqSeqRef.current === seq) {
          setLoadingKey(null);
        }
      }
    },
    [client, connector, viewSpec, activeKey, pushToast],
  );

  useEffect(() => {
    void loadView(false);
    return () => {
      reqSeqRef.current += 1;
    };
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
        pushToast(`Resumed outbound actions for '${connector.name}'.`);
      } else {
        await client.engagePause(connectorPauseScope, "Board paused connector");
        pushToast(`Paused '${connector.name}' outbound actions.`);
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
            {isConnectorPaused && (
              <Badge tone="danger" dot={false}>
                Paused
              </Badge>
            )}
            <Text variant="help">
              {connector.adapter_type} ·{" "}
              {viewPayload
                ? `Synced ${formatRelativeNs(viewPayload.cached_at_ns)}`
                : "Read-through surface"}
            </Text>
          </Inline>

          <Inline gap={8}>
            <Button
              size="compact"
              emphasis={isConnectorPaused ? "filled" : "quiet"}
              tone={isConnectorPaused ? "brand" : "danger"}
              onClick={() => setPauseConfirmOpen(true)}
            >
              {isConnectorPaused ? "Resume connector" : "Pause connector"}
            </Button>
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
        </Inline>

        <Surface variant="surface" density="compact">
          <Inline gap={8} align="center" wrap>
            <Text variant="cap">Employee Access Policy</Text>
            {grantedEmployees.length === 0 ? (
              <Text variant="help">Board only — no employees currently granted outbound actions.</Text>
            ) : (
              grantedEmployees.map((subj) => (
                <Badge key={subj} tone="neutral" dot={false}>
                  {humanActorName(subj, data.agents)}
                </Badge>
              ))
            )}
          </Inline>
        </Surface>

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
                  Reconcile status
                </Button>
              </Inline>
            }
          >
            Reconciling checks the original request safely so the external action cannot run twice. If this service has no lookup API, record its verified outcome manually.
          </Notice>
        ))}

        {!viewSpec ? (
          <Card title={connector.name} description={`Adapter: ${connector.adapter_type}`}>
            <EmptyResult empty="This connected app exposes actions only and does not declare read-through views." />
          </Card>
        ) : viewPayload ? (
          <ViewBlockRenderer
            title={viewSpec.title}
            connectorName={connector.name}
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

      <ConsequenceConfirmDialog
        open={pauseConfirmOpen}
        onOpenChange={setPauseConfirmOpen}
        title={isConnectorPaused ? `Resume "${connector.name}"?` : `Pause "${connector.name}"?`}
        whatChanges={
          isConnectorPaused
            ? `Allows authorized employees to resume calling actions on "${connector.name}".`
            : `Immediately blocks all autonomous outbound calls to "${connector.name}" without pausing the rest of the company.`
        }
        whatStaysUntouched="Read-through Board views, other connected apps, and autonomous internal work continue uninterrupted."
        confirmLabel={isConnectorPaused ? "Resume connector" : "Pause connector"}
        tone={isConnectorPaused ? "brand" : "danger"}
        onConfirm={handleToggleConnectorPause}
      />
    </div>
  );
}
