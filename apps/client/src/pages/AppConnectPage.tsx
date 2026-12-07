import { useEffect, useState, type FormEvent } from "react";
import {
  Badge,
  Button,
  Card,
  Checkbox,
  Inline,
  Notice,
  Select,
  Stack,
  Text,
  TextField,
  TokenInput,
} from "@openboa/yogurt";
import { openExternalUrl } from "../api/desktopBridge";
import type { ConnectorPresetManifest } from "../api/types";
import { SchemaFormFields } from "../external/SchemaFormFields";
import { useCompany } from "../state/companyStore";

const ENV_OPTIONS = [
  { id: "sandbox", label: "Sandbox (isolated default)" },
  { id: "test", label: "Test / staging" },
  { id: "live", label: "Live production (Board confirmation required)" },
];

const AUTH_OPTIONS = [
  { id: "none", label: "No outbound credential" },
  { id: "bearer", label: "Stored secret / bearer token (incl. PAT or HMAC JSON)" },
  { id: "oauth2", label: "OAuth 2.1 (PKCE)" },
];

const INBOUND_OPTIONS = [
  { id: "none", label: "Outbound / read-through only" },
  { id: "webhook", label: "Signed inbound webhook" },
  { id: "stream", label: "Local SSE inbound stream (zero public URL)" },
  { id: "transport", label: "Managed event transport" },
];

export function AppConnectPage() {
  const { client, data, goBack, openAppView, refreshAll, pushToast } = useCompany();

  const [selectedPresetId, setSelectedPresetId] = useState<string | null>(null);
  const [connName, setConnName] = useState("");
  const [adapterType, setAdapterType] = useState("");
  const [env, setEnv] = useState<"sandbox" | "test" | "live">("sandbox");
  const [authKind, setAuthKind] = useState<"none" | "bearer" | "oauth2">("none");
  const [secretRef, setSecretRef] = useState("");
  const [secretValue, setSecretValue] = useState("");
  const [inboundMode, setInboundMode] = useState<"none" | "webhook" | "stream" | "transport">(
    "none",
  );
  const [webhookSecretRef, setWebhookSecretRef] = useState("");
  const [webhookSecretValue, setWebhookSecretValue] = useState("");
  const [allowedHosts, setAllowedHosts] = useState<string[]>([]);
  const [allowHttp, setAllowHttp] = useState(false);
  const [allowPrivateIps, setAllowPrivateIps] = useState(false);
  const [actionPolicies, setActionPolicies] = useState<Record<string, unknown>>({});
  const [configValues, setConfigValues] = useState<Record<string, unknown>>({});
  const [liveConfirmed, setLiveConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);

  // 2-step MCP SHA-256 tool pin preview state
  const [pendingMcpApproval, setPendingMcpApproval] = useState<{
    name: string;
    pins: Array<{ name: string; summary?: string; sha256: string }>;
  } | null>(null);

  useEffect(() => {
    if (!adapterType && data.catalog.length > 0) {
      setAdapterType(data.catalog[0].adapter_type);
    }
  }, [adapterType, data.catalog]);

  const selectedPreset =
    data.catalogPresets.find((p) => p.preset_id === selectedPresetId) ?? null;
  const selectedAdapter =
    data.catalog.find((c) => c.adapter_type === adapterType) ?? data.catalog[0] ?? null;

  const applyPreset = (preset: ConnectorPresetManifest) => {
    setSelectedPresetId(preset.preset_id);
    setConnName(preset.preset_id);
    setAdapterType(preset.adapter_type);
    setEnv(preset.default_environment);
    setAuthKind(preset.default_auth_kind);
    setInboundMode(preset.default_inbound_mode);
    setConfigValues({ ...(preset.default_config ?? {}) });
    const cp = preset.default_call_policy ?? {};
    setAllowedHosts(
      Array.isArray(cp.allowed_hosts) ? cp.allowed_hosts.map((h) => String(h)) : [],
    );
    setAllowHttp(cp.allow_http === true);
    setAllowPrivateIps(cp.allow_private_ips === true);
    setActionPolicies(
      cp.action_policies && typeof cp.action_policies === "object"
        ? { ...(cp.action_policies as Record<string, unknown>) }
        : {},
    );
    const fields = Array.isArray(preset.auth_fields) ? preset.auth_fields : [];
    const primaryField = fields.find((f) => f.target === "secret_ref");
    const whField = fields.find((f) => f.target === "webhook_secret_ref");
    setSecretRef(primaryField?.suggested_key ?? "");
    setWebhookSecretRef(whField?.suggested_key ?? "");
    setSecretValue("");
    setWebhookSecretValue("");
    setPendingMcpApproval(null);
  };

  const handleApprovePins = async () => {
    if (!client || !pendingMcpApproval) return;
    setBusy(true);
    try {
      const targetName = pendingMcpApproval.name;
      const synced = await client.syncConnector(targetName, { approve: true });
      pushToast(`Approved and pinned ${synced.actions.length} MCP tool(s) for '${targetName}'.`);
      setPendingMcpApproval(null);
      await refreshAll();
      openAppView(targetName, "__summary__");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not approve MCP tool pins.");
    } finally {
      setBusy(false);
    }
  };

  const handleRegister = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !connName.trim() || !selectedAdapter) return;
    if (env === "live" && !liveConfirmed) {
      pushToast("Confirm live-environment safety before connecting.");
      return;
    }
    setBusy(true);
    try {
      const targetName = connName.trim();
      let resolvedSecretRef = secretRef.trim();
      let resolvedWhSecretRef = webhookSecretRef.trim();

      if (authKind === "bearer" && secretValue.trim()) {
        if (!resolvedSecretRef) resolvedSecretRef = `${targetName}_token`;
        await client.putSecret(resolvedSecretRef, secretValue.trim());
        setSecretValue("");
      }
      if (inboundMode === "webhook" && webhookSecretValue.trim()) {
        if (!resolvedWhSecretRef) resolvedWhSecretRef = `${targetName}_webhook_secret`;
        await client.putSecret(resolvedWhSecretRef, webhookSecretValue.trim());
        setWebhookSecretValue("");
      }

      const callPolicy: Record<string, unknown> = {};
      if (allowedHosts.length > 0) callPolicy.allowed_hosts = allowedHosts;
      if (allowHttp) callPolicy.allow_http = true;
      if (allowPrivateIps) callPolicy.allow_private_ips = true;
      if (Object.keys(actionPolicies).length > 0) callPolicy.action_policies = actionPolicies;

      const isUnpinnedMcp =
        selectedAdapter.adapter_type === "mcp" &&
        (!configValues.pinned_tool_hashes ||
          typeof configValues.pinned_tool_hashes !== "object" ||
          Object.keys(configValues.pinned_tool_hashes as Record<string, unknown>).length === 0);

      await client.registerConnector({
        name: targetName,
        adapter_type: selectedAdapter.adapter_type,
        environment: env,
        auth_kind: authKind,
        secret_ref: resolvedSecretRef || undefined,
        inbound_mode: inboundMode,
        webhook_secret_ref:
          inboundMode === "webhook" && resolvedWhSecretRef ? resolvedWhSecretRef : undefined,
        call_policy: Object.keys(callPolicy).length > 0 ? callPolicy : undefined,
        config: configValues,
        auto_sync: !isUnpinnedMcp && authKind !== "oauth2",
      });

      if (authKind === "oauth2") {
        const redirectUri = `${window.location.origin}/oauth/callback?connector=${encodeURIComponent(targetName)}`;
        const started = await client.startConnectorOauth(targetName, redirectUri);
        await openExternalUrl(started.authorize_url);
        pushToast(`Registered '${targetName}' and opened OAuth 2.1 authorization.`);
        await refreshAll();
        openAppView(targetName, "__summary__");
        return;
      }

      if (isUnpinnedMcp) {
        try {
          const preview = await client.syncConnector(targetName, { preview: true });
          const pins = preview.pending_pins ?? [];
          if (pins.length > 0) {
            setPendingMcpApproval({ name: targetName, pins });
            pushToast(`Discovered ${pins.length} MCP tool(s) — review and approve pins.`);
            await refreshAll();
            return;
          }
        } catch (previewErr) {
          pushToast(
            previewErr instanceof Error
              ? `Registered '${targetName}', preview pending: ${previewErr.message}`
              : `Registered '${targetName}'; run Sync in Settings when upstream is online.`,
          );
          await refreshAll();
          openAppView(targetName, "__summary__");
          return;
        }
      }

      pushToast(`Connected '${targetName}' (${env}).`);
      await refreshAll();
      if (selectedAdapter.views.length > 0) {
        openAppView(targetName, selectedAdapter.views[0].view_id);
      } else {
        openAppView(targetName, "__summary__");
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not connect external app.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="sd-stage-inner">
      <div>
        <h1 className="sd-md-h1">Connect external app</h1>
        <p className="sd-muted-small">
          Pick a prebuilt preset or installed adapter to attach a service governed by
          Sourdough&apos;s secret-less connector host. Secrets are written once and never exposed to
          employees.
        </p>
      </div>

      {pendingMcpApproval && (
        <Card
          title={`Approve MCP tool pins for "${pendingMcpApproval.name}"`}
          description="Review SHA-256 schema digests before agents can invoke these remote tools."
          headerAction={
            <Button
              type="button"
              emphasis="filled"
              tone="brand"
              size="compact"
              disabled={busy}
              onClick={() => void handleApprovePins()}
            >
              Approve &amp; Pin Tools ({pendingMcpApproval.pins.length})
            </Button>
          }
        >
          <Stack gap={6}>
            {pendingMcpApproval.pins.map((tool) => (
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

      {data.catalogPresets.length > 0 && (
        <section>
          <div className="sd-section-head">
            <span className="sd-section-title">
              Prebuilt connector presets ({data.catalogPresets.length})
            </span>
          </div>
          <div className="sd-catalog-grid">
            {data.catalogPresets.map((preset) => {
              const selected = preset.preset_id === selectedPresetId;
              return (
                <Button
                  key={preset.preset_id}
                  type="button"
                  emphasis="quiet"
                  className="sd-catalog-card"
                  data-selected={selected ? "true" : "false"}
                  aria-pressed={selected}
                  onClick={() => applyPreset(preset)}
                >
                  <Stack gap={6} className="sd-preset-card-body">
                    <Inline gap={6} align="center" wrap>
                      <span className="sd-label">{preset.display_name}</span>
                      <Badge tone="neutral" dot={false}>
                        {preset.category}
                      </Badge>
                    </Inline>
                    <Text variant="help">{preset.description}</Text>
                    <div className="sd-file-chip-row">
                      <Badge tone="brand" dot={false}>
                        {preset.adapter_type}
                      </Badge>
                      {(preset.default_auth_kind === "oauth2" ||
                        Boolean(preset.default_config?.oauth_authorize_url)) && (
                        <Badge dot={false}>OAuth 2.1</Badge>
                      )}
                      {preset.default_inbound_mode === "stream" && (
                        <Badge dot={false}>SSE Stream</Badge>
                      )}
                      {preset.default_inbound_mode === "webhook" && (
                        <Badge dot={false}>Webhook</Badge>
                      )}
                    </div>
                  </Stack>
                </Button>
              );
            })}
          </div>
        </section>
      )}

      {data.catalog.length > 0 && (
        <section>
          <div className="sd-section-head">
            <span className="sd-section-title">Installed adapters ({data.catalog.length})</span>
          </div>
          <div className="sd-catalog-grid">
            {data.catalog.map((adapter) => {
              const selected =
                !selectedPresetId && adapter.adapter_type === selectedAdapter?.adapter_type;
              return (
                <Button
                  key={adapter.adapter_type}
                  type="button"
                  emphasis="quiet"
                  className="sd-catalog-card"
                  data-selected={selected ? "true" : "false"}
                  aria-pressed={selected}
                  onClick={() => {
                    setSelectedPresetId(null);
                    setAdapterType(adapter.adapter_type);
                    setConfigValues({});
                    setActionPolicies({});
                  }}
                >
                  <span className="sd-label sd-mono">{adapter.adapter_type}</span>
                  <div className="sd-file-chip-row">
                    {adapter.capabilities.supports_views && (
                      <Badge tone="brand" dot={false}>
                        {adapter.views.length} live view{adapter.views.length === 1 ? "" : "s"}
                      </Badge>
                    )}
                    {adapter.capabilities.supports_outbound && <Badge dot={false}>Outbound</Badge>}
                    {adapter.capabilities.supports_webhook_inbound && (
                      <Badge dot={false}>Webhooks</Badge>
                    )}
                    {adapter.capabilities.supports_stream_inbound && (
                      <Badge dot={false}>SSE Stream</Badge>
                    )}
                    {adapter.capabilities.supports_reconcile && (
                      <Badge dot={false}>Reconcile</Badge>
                    )}
                  </div>
                </Button>
              );
            })}
          </div>
        </section>
      )}

      <form
        className="sd-card-block"
        style={{ maxInlineSize: 740, gap: 16 }}
        onSubmit={(e) => void handleRegister(e)}
      >
        {selectedPreset?.description && (
          <Notice tone="neutral" title={`${selectedPreset.display_name} preset`}>
            {selectedPreset.description}
          </Notice>
        )}

        <TextField
          id="app-conn-name"
          label="App name"
          placeholder="e.g. github, nautilus_trader, or custom_api"
          value={connName}
          onChange={(e) => setConnName(e.target.value)}
          required
        />

        <div className="sd-radio-cards">
          <Select
            id="app-conn-env"
            label="Environment"
            options={ENV_OPTIONS}
            value={env}
            onValueChange={(next) => {
              setEnv(next as "sandbox" | "test" | "live");
              setLiveConfirmed(false);
            }}
          />
          <Select
            id="app-conn-auth"
            label="Authentication"
            options={AUTH_OPTIONS}
            value={authKind}
            onValueChange={(next) => setAuthKind(next as "none" | "bearer" | "oauth2")}
          />
        </div>

        {authKind !== "none" && (
          <div className="sd-radio-cards">
            <TextField
              id="app-conn-secret"
              label="Secret key name"
              placeholder="e.g. github_pat or nautilus_api_key"
              value={secretRef}
              onChange={(e) => setSecretRef(e.target.value)}
            />
            {authKind === "bearer" && (
              <TextField
                id="app-conn-secret-value"
                type="password"
                label="Secret value (write-only, optional)"
                placeholder="Stored directly in SecretStore; never echoed back"
                value={secretValue}
                onChange={(e) => setSecretValue(e.target.value)}
              />
            )}
          </div>
        )}

        <div className="sd-radio-cards">
          <Select
            id="app-conn-inbound"
            label="Inbound events"
            options={INBOUND_OPTIONS}
            value={inboundMode}
            onValueChange={(next) =>
              setInboundMode(next as "none" | "webhook" | "stream" | "transport")
            }
          />
          {inboundMode === "webhook" && (
            <TextField
              id="app-conn-wh-secret"
              label="Webhook signing secret name"
              placeholder="e.g. nautilus_webhook_secret"
              value={webhookSecretRef}
              onChange={(e) => setWebhookSecretRef(e.target.value)}
            />
          )}
        </div>

        {inboundMode === "webhook" && (
          <TextField
            id="app-conn-wh-secret-value"
            type="password"
            label="Webhook signing secret value (write-only, optional)"
            placeholder="whsec_... stored directly in SecretStore"
            value={webhookSecretValue}
            onChange={(e) => setWebhookSecretValue(e.target.value)}
          />
        )}

        <TokenInput
          label="Allowed outbound hosts (optional)"
          values={allowedHosts}
          placeholder="e.g. api.githubcopilot.com or 127.0.0.1"
          onValuesChange={setAllowedHosts}
        />

        <Inline gap={16} wrap>
          <Checkbox
            label="Allow HTTP (local dev / loopback)"
            checked={allowHttp}
            onCheckedChange={(v) => setAllowHttp(v === true)}
          />
          <Checkbox
            label="Allow private / loopback IPs (127.0.0.1)"
            checked={allowPrivateIps}
            onCheckedChange={(v) => setAllowPrivateIps(v === true)}
          />
        </Inline>

        {selectedAdapter && (
          <SchemaFormFields
            schema={selectedAdapter.config_schema}
            values={configValues}
            onChange={setConfigValues}
          />
        )}

        {env === "live" && (
          <Notice tone="danger" title="Live environment safeguard">
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              <span>
                Live connectors stay denied to autonomous employees by default until explicit Board
                policy allows them.
              </span>
              <Checkbox
                label="I confirm this live production connector configuration."
                checked={liveConfirmed}
                onCheckedChange={(v) => setLiveConfirmed(v === true)}
              />
            </div>
          </Notice>
        )}

        <div className="sd-attention-foot">
          <Button type="button" emphasis="quiet" size="compact" onClick={goBack}>
            Cancel
          </Button>
          <Button
            type="submit"
            emphasis="filled"
            size="compact"
            disabled={
              busy || !connName.trim() || !selectedAdapter || (env === "live" && !liveConfirmed)
            }
          >
            {busy
              ? "Connecting…"
              : authKind === "oauth2"
                ? "Connect & Authorize OAuth"
                : "Connect app"}
          </Button>
        </div>
      </form>
    </div>
  );
}
