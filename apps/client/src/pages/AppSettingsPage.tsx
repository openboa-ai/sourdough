import { useMemo, useState } from "react";
import {
  Badge,
  Button,
  Card,
  Checkbox,
  EmptyResult,
  Inline,
  Select,
  Stack,
  Status,
  Text,
  TextField,
  Textarea,
} from "@openboa/yogurt";
import { openExternalUrl } from "../api/desktopBridge";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";

const EDIT_ENV_OPTIONS = [
  { id: "sandbox", label: "Sandbox" },
  { id: "test", label: "Test / staging" },
  { id: "live", label: "Live production" },
];

export function AppSettingsPage({ connectorName }: { connectorName: string }) {
  const { client, data, goBack, refreshAll, pushToast } = useCompany();

  const connector = useMemo(
    () => data.connectors.find((c) => c.name === connectorName) ?? null,
    [data.connectors, connectorName],
  );

  const [env, setEnv] = useState<"sandbox" | "test" | "live">(
    connector?.environment ?? "sandbox",
  );
  const [secretRef, setSecretRef] = useState(connector?.secret_ref ?? "");
  const [secretValue, setSecretValue] = useState("");
  const [allowHttp, setAllowHttp] = useState(
    Boolean((connector?.call_policy as Record<string, unknown> | undefined)?.allow_http),
  );
  const [allowPrivateIps, setAllowPrivateIps] = useState(
    Boolean((connector?.call_policy as Record<string, unknown> | undefined)?.allow_private_ips),
  );
  const [configJson, setConfigJson] = useState("{}");
  const [pendingPins, setPendingPins] = useState<Array<{
    name: string;
    summary?: string;
    sha256: string;
  }> | null>(null);
  const [saving, setSaving] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);

  if (!connector) {
    return (
      <div className="sd-stage-narrow">
        <EmptyResult empty={`Connector "${connectorName}" not found.`} />
      </div>
    );
  }

  const handleSave = async () => {
    if (!client) return;
    let parsedConfig: Record<string, unknown> = {};
    try {
      const parsed: unknown = JSON.parse(configJson);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        parsedConfig = parsed as Record<string, unknown>;
      }
    } catch {
      pushToast("Config patch must be valid JSON.");
      return;
    }
    setSaving(true);
    try {
      const targetSecretRef = secretRef.trim() || `${connector.name}_token`;
      if (secretValue.trim()) {
        await client.putSecret(targetSecretRef, secretValue.trim());
        setSecretValue("");
      }
      const mergedConfig =
        Object.keys(parsedConfig).length > 0
          ? { ...(connector.config ?? {}), ...parsedConfig }
          : undefined;
      const mergedCallPolicy = {
        ...(connector.call_policy ?? {}),
        allow_http: allowHttp,
        allow_private_ips: allowPrivateIps,
      };
      await client.patchConnector(connector.name, {
        environment: env,
        call_policy: mergedCallPolicy,
        ...(mergedConfig ? { config: mergedConfig } : {}),
        ...(secretRef.trim() ? { secret_ref: secretRef.trim() } : {}),
      });
      pushToast(`Updated '${connector.name}' settings.`);
      await refreshAll();
      goBack();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update connector.");
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    if (!client) return;
    try {
      const res = await client.testConnector(connector.name);
      pushToast(res.ok ? `${connector.name} health check passed.` : res.detail ?? "Test failed.");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Health test failed.");
    }
  };

  const handleSyncPreview = async () => {
    if (!client) return;
    try {
      if (connector.adapter_type === "mcp") {
        const res = await client.syncConnector(connector.name, { preview: true });
        const pins = res.pending_pins ?? [];
        if (pins.length > 0) {
          setPendingPins(pins);
          pushToast(`Previewed ${pins.length} MCP tool(s) — click Approve to pin.`);
          return;
        }
      }
      const res = await client.syncConnector(connector.name);
      pushToast(`Synced ${connector.name}: ${res.actions.length} action(s).`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Sync failed.");
    }
  };

  const handleApprovePins = async () => {
    if (!client) return;
    try {
      const res = await client.syncConnector(connector.name, { approve: true });
      setPendingPins(null);
      pushToast(`Pinned ${res.actions.length} MCP tool(s) for '${connector.name}'.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not approve pins.");
    }
  };

  const handleReconnectOauth = async () => {
    if (!client) return;
    try {
      const redirectUri = `${window.location.origin}/oauth/callback?connector=${encodeURIComponent(connector.name)}`;
      const res = await client.startConnectorOauth(connector.name, redirectUri);
      await openExternalUrl(res.authorize_url);
      pushToast(`Opened OAuth 2.1 authorization for '${connector.name}'.`);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not start OAuth flow.");
    }
  };

  const handleDeleteConfirmed = async () => {
    if (!client) return;
    await client.deleteConnector(connector.name);
    pushToast(`Removed connector '${connector.name}'.`);
    await refreshAll();
    goBack();
  };

  return (
    <div className="sd-stage-narrow">
      <div className="sd-identity-hero">
        <div>
          <h1 className="sd-md-h1" style={{ margin: 0 }}>
            {connector.name}
          </h1>
          <Inline gap={8} align="center" wrap>
            <span className="sd-muted-small sd-mono">
              {connector.adapter_type} · {connector.auth_kind} · {connector.inbound_mode}
            </span>
            {connector.auth_kind !== "none" && (
              <Badge tone={connector.secret_present ? "success" : "warning"} dot={false}>
                {connector.secret_present ? "Secret stored" : "Secret missing"}
              </Badge>
            )}
            {connector.stream_status && (
              <Badge
                tone={connector.stream_status === "connected" ? "success" : "warning"}
                dot
              >
                Stream: {connector.stream_status}
              </Badge>
            )}
          </Inline>
        </div>
        <div className="sd-section-actions">
          <Status
            tone={connector.status === "active" ? "success" : "warning"}
            label={connector.status}
          />
          {connector.auth_kind === "oauth2" && (
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              onClick={() => void handleReconnectOauth()}
            >
              Authorize OAuth
            </Button>
          )}
          <Button type="button" emphasis="quiet" size="compact" onClick={() => void handleTest()}>
            Test
          </Button>
          <Button
            type="button"
            emphasis="quiet"
            size="compact"
            onClick={() => void handleSyncPreview()}
          >
            Sync
          </Button>
        </div>
      </div>

      {pendingPins && (
        <Card
          title="Pending MCP tool schema pins"
          description="Confirm SHA-256 digests before updating pinned tools."
          headerAction={
            <Button
              type="button"
              emphasis="filled"
              tone="brand"
              size="compact"
              onClick={() => void handleApprovePins()}
            >
              Approve &amp; Pin ({pendingPins.length})
            </Button>
          }
        >
          <Stack gap={6}>
            {pendingPins.map((tool) => (
              <Inline key={tool.name} justify="between" gap={12}>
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

      <section className="sd-card-block" style={{ gap: 16 }}>
        <Select
          id="edit-conn-env"
          label="Environment"
          options={EDIT_ENV_OPTIONS}
          value={env}
          onValueChange={(next) => setEnv(next as "sandbox" | "test" | "live")}
        />

        <div className="sd-radio-cards">
          <TextField
            id="edit-conn-secret"
            label="Secret key reference"
            placeholder="Leave empty to keep existing reference"
            value={secretRef}
            onChange={(e) => setSecretRef(e.target.value)}
          />
          <TextField
            id="edit-conn-secret-value"
            type="password"
            label="Rotate secret value (write-only)"
            placeholder="Optional new secret value"
            value={secretValue}
            onChange={(e) => setSecretValue(e.target.value)}
          />
        </div>

        <Inline gap={16} wrap>
          <Checkbox
            label="Allow HTTP (local dev / loopback)"
            checked={allowHttp}
            onCheckedChange={(v) => setAllowHttp(v === true)}
          />
          <Checkbox
            label="Allow private / loopback IPs"
            checked={allowPrivateIps}
            onCheckedChange={(v) => setAllowPrivateIps(v === true)}
          />
        </Inline>

        <Textarea
          id="edit-conn-json"
          label="Configuration patch (JSON)"
          className="sd-mono"
          rows={5}
          value={configJson}
          onChange={(e) => setConfigJson(e.target.value)}
        />

        <div className="sd-attention-foot">
          <Button
            type="button"
            emphasis="quiet"
            tone="danger"
            size="compact"
            onClick={() => setConfirmDelete(true)}
          >
            Remove connector
          </Button>
          <div className="sd-section-actions">
            <Button type="button" emphasis="quiet" size="compact" onClick={goBack}>
              Cancel
            </Button>
            <Button
              type="button"
              emphasis="filled"
              size="compact"
              disabled={saving}
              onClick={() => void handleSave()}
            >
              {saving ? "Saving…" : "Save changes"}
            </Button>
          </div>
        </div>
      </section>

      <ConsequenceConfirmDialog
        open={confirmDelete}
        onOpenChange={setConfirmDelete}
        title={`Remove "${connector.name}" connector?`}
        whatChanges={`Unregisters '${connector.name}', removes its Apps sidebar view, and blocks further outbound calls through this connector.`}
        whatStaysUntouched="Historical ledger entries, audit logs, and /repo commits remain intact."
        confirmLabel="Remove connector"
        tone="danger"
        onConfirm={handleDeleteConfirmed}
      />
    </div>
  );
}
