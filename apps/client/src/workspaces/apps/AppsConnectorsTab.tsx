import { Badge, Button, Card, EmptyResult, Inline, Stack, Status, Text } from "@openboa/yogurt";
import { useState } from "react";
import { openExternalUrl } from "../../api/desktopBridge";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { useCompany } from "../../state/companyStore";
import { isDesktopWebView } from "../../state/format";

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
  const [pendingPinReview, setPendingPinReview] = useState<{
    connectorName: string;
    pins: Array<{ name: string; summary?: string; sha256: string }>;
  } | null>(null);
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

  const handleConnectorOp = async (name: string, op: "test" | "sync" | "delete") => {
    if (!client || !connected) return;
    try {
      if (op === "test") {
        const res = await client.testConnector(name);
        pushToast(`${name}: ${res.ok ? "Connected" : "Issue"} (${res.detail})`);
      } else if (op === "sync") {
        const conn = data.connectors.find((c) => c.name === name);
        const cat = conn
          ? data.catalog.find((a) => a.adapter_type === conn.adapter_type)
          : undefined;
        if (cat?.capabilities.supports_pinning) {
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
      } else {
        await client.deleteConnector(name);
        pushToast(`Disconnected '${name}'.`);
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : `Could not ${op} '${name}'.`);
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

  return (
    <div className="sd-system-wide" aria-label="Connected external apps">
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
                {data.connectors.map((c) => {
                  const cat = data.catalog.find((a) => a.adapter_type === c.adapter_type);
                  const isPaused = (data.status?.active_pauses ?? []).includes(
                    `connector:${c.name}`,
                  );
                  const outboundSummary = `${(c.actions ?? []).length} action(s)`;
                  const inboundSummary =
                    c.inbound_mode === "stream"
                      ? `stream (${c.stream_status ?? "starting"})`
                      : c.inbound_mode;
                  const viewsSummary = `${c.views.length} view(s)`;

                  return (
                    <tr key={c.connector_id || c.name}>
                      <td>
                        <span className="sd-label">{c.name}</span>
                        <span className="sd-acct-subcode">
                          {c.adapter_type} · {c.auth_kind}
                          {c.auth_kind !== "none"
                            ? c.secret_present === false
                              ? " · secret missing"
                              : " · secret stored"
                            : ""}
                        </span>
                      </td>
                      <td>
                        <span className="sd-mono sd-muted-small">
                          Out: {outboundSummary} · In: {inboundSummary} · Views: {viewsSummary}
                        </span>
                      </td>
                      <td>
                        <Badge
                          tone={
                            c.ledger_authority === "authoritative"
                              ? "danger"
                              : c.ledger_authority === "simulated"
                                ? "warning"
                                : "neutral"
                          }
                          dot={false}
                        >
                          {c.ledger_authority === "none"
                            ? c.target_binding?.account_label || "non-ledger"
                            : `ledger:${c.ledger_authority}`}
                        </Badge>
                      </td>
                      <td>
                        <Status
                          tone={
                            isPaused
                              ? "danger"
                              : c.auth_kind !== "none" && c.secret_present === false
                                ? "warning"
                                : c.status === "active"
                                  ? "success"
                                  : "neutral"
                          }
                          label={isPaused ? "paused" : c.status}
                        />
                      </td>
                      <td data-align="right">
                        <div className="sd-section-actions" style={{ justifyContent: "flex-end" }}>
                          {c.views.length > 0 && (
                            <Button
                              type="button"
                              emphasis="quiet"
                              size="compact"
                              onClick={() => openAppView(c.name, c.views[0].view_id)}
                            >
                              Open
                            </Button>
                          )}
                          <Button
                            type="button"
                            emphasis="quiet"
                            size="compact"
                            onClick={() => openAppSettings(c.name)}
                          >
                            Configure
                          </Button>
                          {(c.auth_kind === "oauth2" || cat?.oauth_config) && (
                            <Button
                              type="button"
                              emphasis="quiet"
                              size="compact"
                              disabled={offline}
                              onClick={() => void handleStartOauth(c.name)}
                            >
                              Authorize
                            </Button>
                          )}
                          <Button
                            type="button"
                            emphasis="quiet"
                            size="compact"
                            disabled={offline}
                            onClick={() => void handleConnectorOp(c.name, "test")}
                          >
                            Test
                          </Button>
                          <Button
                            type="button"
                            emphasis="quiet"
                            size="compact"
                            disabled={offline}
                            onClick={() => void handleConnectorOp(c.name, "sync")}
                          >
                            Sync
                          </Button>
                          <Button
                            type="button"
                            emphasis="quiet"
                            tone="danger"
                            size="compact"
                            disabled={offline}
                            onClick={() => setPendingRemoveConnector(c.name)}
                          >
                            Remove
                          </Button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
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
          onConfirm={() => handleConnectorOp(pendingRemoveConnector, "delete")}
        />
      )}
    </div>
  );
}
