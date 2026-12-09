import { Badge, Button, Card, EmptyResult, Inline, Stack, Status, Text } from "@openboa/yogurt";
import { useState } from "react";
import { openExternalUrl } from "../../api/desktopBridge";
import type { ConnectorCatalogEntry, ConnectorItem } from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { useCompany } from "../../state/companyStore";
import { isDesktopWebView } from "../../state/format";

type PendingPinReview = {
  connectorName: string;
  pins: Array<{ name: string; summary?: string; sha256: string }>;
};

function connectorSecretSummary(c: ConnectorItem): string {
  if (c.auth_kind === "none") return "";
  return c.secret_present === false ? " · secret missing" : " · secret stored";
}

function connectorLedgerBadge(c: ConnectorItem): {
  tone: "danger" | "warning" | "neutral";
  label: string;
} {
  const tone =
    c.ledger_authority === "authoritative"
      ? "danger"
      : c.ledger_authority === "simulated"
        ? "warning"
        : "neutral";
  const label =
    c.ledger_authority === "none"
      ? c.target_binding?.account_label || "non-ledger"
      : `ledger:${c.ledger_authority}`;
  return { tone, label };
}

function connectorStatusProps(
  c: ConnectorItem,
  isPaused: boolean,
): { tone: "danger" | "warning" | "success" | "neutral"; label: string } {
  if (isPaused) return { tone: "danger", label: "paused" };
  if (c.auth_kind !== "none" && c.secret_present === false) {
    return { tone: "warning", label: c.status };
  }
  return { tone: c.status === "active" ? "success" : "neutral", label: c.status };
}

function ConnectorRow({
  connector: c,
  catalogEntry: cat,
  isPaused,
  offline,
  onOpenView,
  onOpenSettings,
  onStartOauth,
  onTest,
  onSync,
  onRequestRemove,
}: {
  connector: ConnectorItem;
  catalogEntry: ConnectorCatalogEntry | undefined;
  isPaused: boolean;
  offline: boolean;
  onOpenView: (name: string, viewId: string) => void;
  onOpenSettings: (name: string) => void;
  onStartOauth: (name: string) => void;
  onTest: (name: string) => void;
  onSync: (name: string) => void;
  onRequestRemove: (name: string) => void;
}) {
  const outboundSummary = `${(c.actions ?? []).length} action(s)`;
  const inboundSummary =
    c.inbound_mode === "stream" ? `stream (${c.stream_status ?? "starting"})` : c.inbound_mode;
  const viewsSummary = `${c.views.length} view(s)`;
  const ledgerBadge = connectorLedgerBadge(c);
  const statusProps = connectorStatusProps(c, isPaused);
  const firstView = c.views[0];
  const supportsOauth = c.auth_kind === "oauth2" || Boolean(cat?.oauth_config);

  return (
    <tr>
      <td>
        <span className="sd-label">{c.name}</span>
        <span className="sd-acct-subcode">
          {c.adapter_type} · {c.auth_kind}
          {connectorSecretSummary(c)}
        </span>
      </td>
      <td>
        <span className="sd-mono sd-muted-small">
          Out: {outboundSummary} · In: {inboundSummary} · Views: {viewsSummary}
        </span>
      </td>
      <td>
        <Badge tone={ledgerBadge.tone} dot={false}>
          {ledgerBadge.label}
        </Badge>
      </td>
      <td>
        <Status tone={statusProps.tone} label={statusProps.label} />
      </td>
      <td data-align="right">
        <div className="sd-section-actions sd-justify-end">
          {firstView && (
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              onClick={() => onOpenView(c.name, firstView.view_id)}
            >
              Open
            </Button>
          )}
          <Button
            type="button"
            emphasis="quiet"
            size="compact"
            onClick={() => onOpenSettings(c.name)}
          >
            Configure
          </Button>
          {supportsOauth && (
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              disabled={offline}
              onClick={() => onStartOauth(c.name)}
            >
              Authorize
            </Button>
          )}
          <Button
            type="button"
            emphasis="quiet"
            size="compact"
            disabled={offline}
            onClick={() => onTest(c.name)}
          >
            Test
          </Button>
          <Button
            type="button"
            emphasis="quiet"
            size="compact"
            disabled={offline}
            onClick={() => onSync(c.name)}
          >
            Sync
          </Button>
          <Button
            type="button"
            emphasis="quiet"
            tone="danger"
            size="compact"
            disabled={offline}
            onClick={() => onRequestRemove(c.name)}
          >
            Remove
          </Button>
        </div>
      </td>
    </tr>
  );
}

function supportsConnectorPinning(
  connectors: ConnectorItem[],
  catalog: ConnectorCatalogEntry[],
  name: string,
): boolean {
  const conn = connectors.find((c) => c.name === name);
  const cat = conn ? catalog.find((a) => a.adapter_type === conn.adapter_type) : undefined;
  return Boolean(cat?.capabilities.supports_pinning);
}

export function AppsConnectorsTab() {
  const {
    connected,
    baseUrl,
    client,
    data,
    openConnectApp,
    openAppSettings,
    openAppView,
    refreshAll,
    pushToast,
  } = useCompany();

  const [pendingRemoveConnector, setPendingRemoveConnector] = useState<string | null>(null);
  const [pendingPinReview, setPendingPinReview] = useState<PendingPinReview | null>(null);
  const offline = !connected || !client;

  const handleStartOauth = async (name: string) => {
    if (!client || !connected) return;
    try {
      const origin =
        isDesktopWebView() && baseUrl ? baseUrl.replace(/\/+$/, "") : window.location.origin;
      const redirectUri = `${origin}/oauth/callback`;
      const res = await client.startConnectorOauth(name, redirectUri);
      await openExternalUrl(res.authorize_url);
      pushToast(`Opened OAuth authorization for '${name}'.`);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not start OAuth flow.");
    }
  };

  const handleTestConnector = async (name: string) => {
    if (!client || !connected) return;
    try {
      const res = await client.testConnector(name);
      pushToast(`${name}: ${res.ok ? "Connected" : "Issue"} (${res.detail})`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : `Could not test '${name}'.`);
    }
  };

  const handleSyncConnector = async (name: string) => {
    if (!client || !connected) return;
    try {
      if (supportsConnectorPinning(data.connectors, data.catalog, name)) {
        const preview = await client.syncConnector(name, { preview: true });
        const pins = preview.pending_pins ?? [];
        if (pins.length > 0) {
          setPendingPinReview({ connectorName: name, pins });
          pushToast(`Previewed ${pins.length} tool(s) for '${name}' — review and approve pins.`);
          return;
        }
      }
      const res = await client.syncConnector(name);
      pushToast(`Synced ${name}: ${res.actions.length} action(s) verified.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : `Could not sync '${name}'.`);
    }
  };

  const handleDeleteConnector = async (name: string) => {
    if (!client || !connected) return;
    try {
      await client.deleteConnector(name);
      pushToast(`Disconnected '${name}'.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : `Could not delete '${name}'.`);
    }
  };

  const handleApprovePins = async () => {
    if (!client || !connected || !pendingPinReview) return;
    try {
      const expectedPins = Object.fromEntries(
        pendingPinReview.pins.map((tool) => [tool.name, tool.sha256]),
      );
      const res = await client.syncConnector(pendingPinReview.connectorName, {
        approve: true,
        expected_pins: expectedPins,
      });
      pushToast(
        `Approved and pinned ${res.actions.length} tool(s) for '${pendingPinReview.connectorName}'.`,
      );
      setPendingPinReview(null);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not approve tool pins.");
    }
  };

  const activePauses = data.status?.active_pauses ?? [];

  return (
    <section className="sd-system-wide" aria-label="Connected external apps">
      {pendingPinReview && (
        <Card
          title={`Approve tool schema pins for "${pendingPinReview.connectorName}"`}
          description="Verify SHA-256 digests before updating pinned remote tools."
          headerAction={
            <Inline gap={6}>
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => setPendingPinReview(null)}
              >
                Cancel
              </Button>
              <Button
                type="button"
                emphasis="filled"
                tone="brand"
                size="compact"
                disabled={offline}
                onClick={() => void handleApprovePins()}
              >
                Approve &amp; Pin ({pendingPinReview.pins.length})
              </Button>
            </Inline>
          }
        >
          <Stack gap={6}>
            {pendingPinReview.pins.map((tool) => (
              <Inline key={tool.name} justify="between" gap={12} wrap>
                <span className="sd-label sd-mono">
                  {tool.name}
                  {tool.summary ? ` — ${tool.summary}` : ""}
                </span>
                <Text variant="meta">{tool.sha256.slice(0, 16)}…</Text>
              </Inline>
            ))}
          </Stack>
        </Card>
      )}

      <section>
        <div className="sd-section-head">
          <span className="sd-section-title">
            Connected external apps ({data.connectors.length})
          </span>
          <Button type="button" emphasis="filled" size="compact" onClick={openConnectApp}>
            Connect app
          </Button>
        </div>

        {data.connectors.length === 0 ? (
          <EmptyResult empty="No external apps connected yet." />
        ) : (
          <div className="sd-table-scroll">
            <table className="sd-data-table">
              <thead>
                <tr>
                  <th scope="col">App</th>
                  <th scope="col">3-Channel Status</th>
                  <th scope="col">Target / Ledger</th>
                  <th scope="col">Status</th>
                  <th scope="col" data-align="right">
                    Actions
                  </th>
                </tr>
              </thead>
              <tbody>
                {data.connectors.map((c) => (
                  <ConnectorRow
                    key={c.connector_id || c.name}
                    connector={c}
                    catalogEntry={data.catalog.find((a) => a.adapter_type === c.adapter_type)}
                    isPaused={activePauses.includes(`connector:${c.name}`)}
                    offline={offline}
                    onOpenView={openAppView}
                    onOpenSettings={openAppSettings}
                    onStartOauth={(name) => void handleStartOauth(name)}
                    onTest={(name) => void handleTestConnector(name)}
                    onSync={(name) => void handleSyncConnector(name)}
                    onRequestRemove={setPendingRemoveConnector}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {pendingRemoveConnector && (
        <ConsequenceConfirmDialog
          open={Boolean(pendingRemoveConnector)}
          onOpenChange={(open) => {
            if (!open) setPendingRemoveConnector(null);
          }}
          title={`Remove "${pendingRemoveConnector}" connector?`}
          whatChanges={`Unregisters '${pendingRemoveConnector}' and blocks further outbound calls through it.`}
          whatStaysUntouched="Historical ledger entries, audit logs, and /repo commits remain intact."
          confirmLabel="Remove connector"
          tone="danger"
          onConfirm={() => handleDeleteConnector(pendingRemoveConnector)}
        />
      )}
    </section>
  );
}
