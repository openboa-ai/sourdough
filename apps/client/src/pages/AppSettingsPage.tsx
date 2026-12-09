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
  Textarea,
  TextField,
} from "@openboa/yogurt";
import { useMemo, useState } from "react";
import type { SourdoughAdminClient } from "../api/client";
import { openExternalUrl } from "../api/desktopBridge";
import type { ConnectorItem, JsonObject, LedgerAuthority } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import { isDesktopWebView } from "../state/format";
import styles from "./Pages.module.css";

const EDIT_LEDGER_AUTHORITY_OPTIONS = [
  { id: "none", label: "None (non-ledger)" },
  { id: "simulated", label: "Simulated (isolated from ledger)" },
  { id: "authoritative", label: "Authoritative (Corporate Ledger eligible, L5 gated)" },
];

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isLedgerAuthority(value: string): value is LedgerAuthority {
  return value === "none" || value === "simulated" || value === "authoritative";
}

function readCallPolicyFlag(callPolicy: unknown, key: string): boolean {
  if (!isJsonObject(callPolicy)) return false;
  return Boolean(callPolicy[key]);
}

function parseConfigPatchJson(raw: string): { ok: true; value: JsonObject } | { ok: false } {
  try {
    const parsed: unknown = JSON.parse(raw);
    return { ok: true, value: isJsonObject(parsed) ? parsed : {} };
  } catch {
    return { ok: false };
  }
}

async function maybeRotateSecret(params: {
  client: SourdoughAdminClient;
  connectorName: string;
  secretRef: string;
  secretValue: string;
  onStored: (nextRef: string) => void;
}): Promise<string> {
  const trimmedRef = params.secretRef.trim();
  const trimmedValue = params.secretValue.trim();
  if (!trimmedValue) return trimmedRef;
  const targetRef = trimmedRef || `${params.connectorName}_token`;
  const stored = await params.client.putSecret(targetRef, trimmedValue);
  const resolvedRef = stored?.secret_ref || targetRef;
  params.onStored(resolvedRef);
  return resolvedRef;
}

function AppSettingsHero({
  connector,
  offline,
  onReconnectOauth,
  onTest,
  onSync,
}: {
  connector: ConnectorItem;
  offline: boolean;
  onReconnectOauth: () => void;
  onTest: () => void;
  onSync: () => void;
}) {
  return (
    <div className="sd-identity-hero">
      <div>
        <h1 className="sd-md-h1 sd-m-0">{connector.name}</h1>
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
            <Badge tone={connector.stream_status === "connected" ? "success" : "warning"} dot>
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
            disabled={offline}
            onClick={onReconnectOauth}
          >
            Authorize OAuth
          </Button>
        )}
        <Button type="button" emphasis="quiet" size="compact" disabled={offline} onClick={onTest}>
          Test
        </Button>
        <Button type="button" emphasis="quiet" size="compact" disabled={offline} onClick={onSync}>
          Sync
        </Button>
      </div>
    </div>
  );
}

function PendingPinsCard({
  pendingPins,
  offline,
  onApprove,
}: {
  pendingPins: ReadonlyArray<{ name: string; summary?: string; sha256: string }>;
  offline: boolean;
  onApprove: () => void;
}) {
  return (
    <Card
      title="Pending tool schema pins"
      description="Confirm SHA-256 digests before updating pinned tools."
      headerAction={
        <Button
          type="button"
          emphasis="filled"
          tone="brand"
          size="compact"
          disabled={offline}
          onClick={onApprove}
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
  );
}

export function AppSettingsPage({ connectorName }: { connectorName: string }) {
  const { connected, baseUrl, client, data, goBack, refreshAll, pushToast } = useCompany();

  const connector = useMemo(
    () => data.connectors.find((c) => c.name === connectorName) ?? null,
    [data.connectors, connectorName],
  );
  const adapterCatalog = useMemo(
    () =>
      connector
        ? (data.catalog.find((a) => a.adapter_type === connector.adapter_type) ?? null)
        : null,
    [connector, data.catalog],
  );

  const [ledgerAuthority, setLedgerAuthority] = useState<LedgerAuthority>(
    connector?.ledger_authority ?? "none",
  );
  const [accountLabel, setAccountLabel] = useState(connector?.target_binding?.account_label ?? "");
  const [secretRef, setSecretRef] = useState(connector?.secret_ref ?? "");
  const [secretValue, setSecretValue] = useState("");
  const [allowHttp, setAllowHttp] = useState(
    readCallPolicyFlag(connector?.call_policy, "allow_http"),
  );
  const [allowPrivateIps, setAllowPrivateIps] = useState(
    readCallPolicyFlag(connector?.call_policy, "allow_private_ips"),
  );

  const serverConfigJson = JSON.stringify(connector?.config ?? {}, null, 2);
  const configSourceKey = `${connector?.connector_id ?? ""}:${serverConfigJson}`;
  const [configDraft, setConfigDraft] = useState<{ key: string; value: string }>(() => ({
    key: configSourceKey,
    value: serverConfigJson,
  }));
  const configJson = configDraft.key === configSourceKey ? configDraft.value : serverConfigJson;
  const setConfigJson = (value: string) => setConfigDraft({ key: configSourceKey, value });

  const [pendingPins, setPendingPins] = useState<Array<{
    name: string;
    summary?: string;
    sha256: string;
  }> | null>(null);
  const [saving, setSaving] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [confirmLiveSwitch, setConfirmLiveSwitch] = useState(false);
  const offline = !connected || !client;

  if (!connector) {
    return (
      <div className="sd-stage-narrow">
        <EmptyResult empty={`Connector "${connectorName}" not found.`} />
      </div>
    );
  }

  const executeSave = async () => {
    if (!client || !connected) return;
    const parsed = parseConfigPatchJson(configJson);
    if (!parsed.ok) {
      pushToast("Config patch must be valid JSON.");
      return;
    }
    setSaving(true);
    try {
      const nextSecretRef = await maybeRotateSecret({
        client,
        connectorName: connector.name,
        secretRef,
        secretValue,
        onStored: (resolvedRef) => {
          setSecretRef(resolvedRef);
          setSecretValue("");
        },
      });
      await client.patchConnector(connector.name, {
        ledger_authority: ledgerAuthority,
        target_binding: { account_label: accountLabel.trim() },
        call_policy: {
          allow_http: allowHttp,
          allow_private_ips: allowPrivateIps,
        },
        ...(Object.keys(parsed.value).length > 0 ? { config: parsed.value } : {}),
        ...(nextSecretRef ? { secret_ref: nextSecretRef } : {}),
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

  const handleSave = () => {
    if (offline) return;
    if (ledgerAuthority === "authoritative" && connector.ledger_authority !== "authoritative") {
      setConfirmLiveSwitch(true);
      return;
    }
    void executeSave();
  };

  const handleTest = async () => {
    if (!client || !connected) return;
    try {
      const res = await client.testConnector(connector.name);
      pushToast(res.ok ? `${connector.name} health check passed.` : (res.detail ?? "Test failed."));
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Health test failed.");
    }
  };

  const handleSyncPreview = async () => {
    if (!client || !connected) return;
    try {
      if (adapterCatalog?.capabilities.supports_pinning) {
        const res = await client.syncConnector(connector.name, { preview: true });
        const pins = res.pending_pins ?? [];
        if (pins.length > 0) {
          setPendingPins(pins);
          pushToast(`Previewed ${pins.length} tool(s) — click Approve to pin SHA-256 hashes.`);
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
    if (!client || !connected || !pendingPins) return;
    try {
      const expectedPins = Object.fromEntries(pendingPins.map((tool) => [tool.name, tool.sha256]));
      const res = await client.syncConnector(connector.name, {
        approve: true,
        expected_pins: expectedPins,
      });
      setPendingPins(null);
      pushToast(`Pinned ${res.actions.length} tool(s) for '${connector.name}'.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not approve pins.");
    }
  };

  const handleReconnectOauth = async () => {
    if (!client || !connected) return;
    try {
      const origin =
        isDesktopWebView() && baseUrl ? baseUrl.replace(/\/+$/, "") : window.location.origin;
      const redirectUri = `${origin}/oauth/callback`;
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
      <AppSettingsHero
        connector={connector}
        offline={offline}
        onReconnectOauth={() => void handleReconnectOauth()}
        onTest={() => void handleTest()}
        onSync={() => void handleSyncPreview()}
      />

      {pendingPins && (
        <PendingPinsCard
          pendingPins={pendingPins}
          offline={offline}
          onApprove={() => void handleApprovePins()}
        />
      )}

      <section className={`sd-card-block ${styles.spaciousCard}`}>
        <div className="sd-radio-cards">
          <Select
            id="edit-conn-ledger-authority"
            label="Ledger authority"
            options={EDIT_LEDGER_AUTHORITY_OPTIONS}
            value={ledgerAuthority}
            onValueChange={(next) => {
              if (isLedgerAuthority(next)) setLedgerAuthority(next);
            }}
          />
          <TextField
            id="edit-conn-target-account"
            label="Target account / binding label"
            placeholder="e.g. acme-org or billing-prod"
            value={accountLabel}
            onChange={(e) => setAccountLabel(e.target.value)}
          />
        </div>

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
            disabled={offline}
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
              disabled={offline || saving}
              onClick={handleSave}
            >
              {saving ? "Saving…" : "Save changes"}
            </Button>
          </div>
        </div>
      </section>

      <ConsequenceConfirmDialog
        open={confirmLiveSwitch}
        onOpenChange={setConfirmLiveSwitch}
        title={`Promote "${connector.name}" to authoritative ledger access?`}
        whatChanges={`Changes '${connector.name}' from ledger_authority='${connector.ledger_authority}' to 'authoritative', making settled events eligible for Corporate General Ledger posting (gated by Readiness L5).`}
        whatStaysUntouched="Existing employee grant policies and company.external_effect_policy remain unchanged."
        confirmLabel="Promote to authoritative"
        tone="danger"
        requireHold
        onConfirm={executeSave}
      />

      <ConsequenceConfirmDialog
        open={confirmDelete}
        onOpenChange={setConfirmDelete}
        title={`Remove "${connector.name}" connector?`}
        whatChanges={`Unregisters '${connector.name}', removes it from Apps, and blocks further outbound calls through this connector.`}
        whatStaysUntouched="Historical ledger entries, audit logs, and /repo commits remain intact."
        confirmLabel="Remove connector"
        tone="danger"
        onConfirm={handleDeleteConfirmed}
      />
    </div>
  );
}
