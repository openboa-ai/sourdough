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
import { type FormEvent, useState } from "react";
import type { SourdoughAdminClient } from "../api/client";
import { openExternalUrl } from "../api/desktopBridge";
import type {
  ConnectorCatalogEntry,
  ConnectorPresetManifest,
  JsonObject,
  LedgerAuthority,
} from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { SchemaFormFields } from "../components/SchemaFormFields";
import { useCompany } from "../state/companyStore";
import { isDesktopWebView } from "../state/format";
import styles from "./Pages.module.css";

type AuthKind = "none" | "bearer" | "oauth2";
type InboundMode = "none" | "webhook" | "stream" | "transport";

interface PendingPinEntry {
  name: string;
  summary?: string;
  sha256: string;
}

const LEDGER_AUTHORITY_OPTIONS = [
  { id: "none", label: "None (general tool / SaaS — default)" },
  { id: "simulated", label: "Simulated (paper / test settlement, isolated from ledger)" },
  { id: "authoritative", label: "Authoritative (Corporate Ledger eligible, L5 gated)" },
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

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isLedgerAuthority(value: string): value is LedgerAuthority {
  return value === "none" || value === "simulated" || value === "authoritative";
}

function isAuthKind(value: string): value is AuthKind {
  return value === "none" || value === "bearer" || value === "oauth2";
}

function isInboundMode(value: string): value is InboundMode {
  return value === "none" || value === "webhook" || value === "stream" || value === "transport";
}

function buildCallPolicy(params: {
  allowedHosts: readonly string[];
  allowHttp: boolean;
  allowPrivateIps: boolean;
  actionPolicies: JsonObject;
}): JsonObject {
  const callPolicy: JsonObject = {};
  if (params.allowedHosts.length > 0) callPolicy.allowed_hosts = [...params.allowedHosts];
  if (params.allowHttp) callPolicy.allow_http = true;
  if (params.allowPrivateIps) callPolicy.allow_private_ips = true;
  if (Object.keys(params.actionPolicies).length > 0) {
    callPolicy.action_policies = params.actionPolicies;
  }
  return callPolicy;
}

function hasPreconfiguredToolPins(configValues: JsonObject): boolean {
  const pins = configValues.pinned_tool_hashes;
  return isJsonObject(pins) && Object.keys(pins).length > 0;
}

async function persistRegistrationSecrets(params: {
  client: SourdoughAdminClient;
  targetName: string;
  authKind: AuthKind;
  secretRef: string;
  secretValue: string;
  inboundMode: InboundMode;
  webhookSecretRef: string;
  webhookSecretValue: string;
  onClearSecretValue: () => void;
  onClearWebhookSecretValue: () => void;
}): Promise<{ resolvedSecretRef: string; resolvedWhSecretRef: string }> {
  let resolvedSecretRef = params.secretRef.trim();
  let resolvedWhSecretRef = params.webhookSecretRef.trim();

  if (params.authKind === "bearer" && params.secretValue.trim()) {
    const key = resolvedSecretRef || `${params.targetName}_token`;
    const stored = await params.client.putSecret(key, params.secretValue.trim());
    resolvedSecretRef = stored?.secret_ref || key;
    params.onClearSecretValue();
  }
  if (params.inboundMode === "webhook" && params.webhookSecretValue.trim()) {
    const key = resolvedWhSecretRef || `${params.targetName}_webhook_secret`;
    const storedWh = await params.client.putSecret(key, params.webhookSecretValue.trim());
    resolvedWhSecretRef = storedWh?.secret_ref || key;
    params.onClearWebhookSecretValue();
  }

  return { resolvedSecretRef, resolvedWhSecretRef };
}

async function runPostRegisterFlow(params: {
  client: SourdoughAdminClient;
  baseUrl: string;
  targetName: string;
  authKind: AuthKind;
  ledgerAuthority: LedgerAuthority;
  needsPinReview: boolean;
  selectedAdapter: ConnectorCatalogEntry;
  pushToast: (msg: string) => void;
  refreshAll: () => Promise<void>;
  openAppView: (connectorName: string, viewId: string) => void;
  onPendingPins: (pending: { name: string; pins: PendingPinEntry[] }) => void;
}): Promise<void> {
  const {
    client,
    baseUrl,
    targetName,
    authKind,
    ledgerAuthority,
    needsPinReview,
    selectedAdapter,
    pushToast,
    refreshAll,
    openAppView,
    onPendingPins,
  } = params;

  if (authKind === "oauth2") {
    const origin =
      isDesktopWebView() && baseUrl ? baseUrl.replace(/\/+$/, "") : window.location.origin;
    const redirectUri = `${origin}/oauth/callback`;
    const started = await client.startConnectorOauth(targetName, redirectUri);
    await openExternalUrl(started.authorize_url);
    pushToast(`Registered '${targetName}' and opened OAuth 2.1 authorization.`);
    await refreshAll();
    openAppView(targetName, "__summary__");
    return;
  }

  if (needsPinReview) {
    try {
      const preview = await client.syncConnector(targetName, { preview: true });
      const pins = preview.pending_pins ?? [];
      if (pins.length > 0) {
        onPendingPins({ name: targetName, pins });
        pushToast(`Discovered ${pins.length} tool(s) — review and approve SHA-256 pins.`);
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

  pushToast(`Connected '${targetName}' (${ledgerAuthority}).`);
  await refreshAll();
  const firstView = (selectedAdapter.views ?? [])[0];
  openAppView(targetName, firstView ? firstView.view_id : "__summary__");
}

function PendingPinApprovalCard({
  pending,
  disabled,
  onApprove,
}: {
  pending: { name: string; pins: PendingPinEntry[] };
  disabled: boolean;
  onApprove: () => void;
}) {
  return (
    <Card
      title={`Approve tool pins for "${pending.name}"`}
      description="Review SHA-256 schema digests before employees can invoke these remote tools."
      headerAction={
        <Button
          type="button"
          emphasis="filled"
          tone="brand"
          size="compact"
          disabled={disabled}
          onClick={onApprove}
        >
          Approve &amp; Pin Tools ({pending.pins.length})
        </Button>
      }
    >
      <Stack gap={6}>
        {pending.pins.map((tool) => (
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
  );
}

function PresetCatalogSection({
  presets,
  selectedPresetId,
  onSelectPreset,
}: {
  presets: readonly ConnectorPresetManifest[];
  selectedPresetId: string | null;
  onSelectPreset: (preset: ConnectorPresetManifest) => void;
}) {
  if (presets.length === 0) return null;
  return (
    <section>
      <div className="sd-section-head">
        <span className="sd-section-title">Prebuilt connector presets ({presets.length})</span>
      </div>
      <div className="sd-catalog-grid">
        {presets.map((preset) => {
          const selected = preset.preset_id === selectedPresetId;
          const hasOauth =
            preset.default_auth_kind === "oauth2" ||
            Boolean(preset.default_config?.oauth_authorize_url);
          return (
            <Button
              key={preset.preset_id}
              type="button"
              emphasis="quiet"
              className="sd-catalog-card"
              data-selected={selected ? "true" : "false"}
              aria-pressed={selected}
              onClick={() => onSelectPreset(preset)}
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
                  {hasOauth && <Badge dot={false}>OAuth 2.1</Badge>}
                  {preset.default_inbound_mode === "stream" && (
                    <Badge dot={false}>SSE Stream</Badge>
                  )}
                  {preset.default_inbound_mode === "webhook" && <Badge dot={false}>Webhook</Badge>}
                </div>
              </Stack>
            </Button>
          );
        })}
      </div>
    </section>
  );
}

function AdapterCatalogSection({
  catalog,
  selectedPresetId,
  selectedAdapterType,
  onSelectAdapter,
}: {
  catalog: readonly ConnectorCatalogEntry[];
  selectedPresetId: string | null;
  selectedAdapterType: string | undefined;
  onSelectAdapter: (adapterType: string) => void;
}) {
  if (catalog.length === 0) return null;
  return (
    <section>
      <div className="sd-section-head">
        <span className="sd-section-title">Installed adapters ({catalog.length})</span>
      </div>
      <div className="sd-catalog-grid">
        {catalog.map((adapter) => {
          const selected = !selectedPresetId && adapter.adapter_type === selectedAdapterType;
          const viewCount = (adapter.views ?? []).length;
          return (
            <Button
              key={adapter.adapter_type}
              type="button"
              emphasis="quiet"
              className="sd-catalog-card"
              data-selected={selected ? "true" : "false"}
              aria-pressed={selected}
              onClick={() => onSelectAdapter(adapter.adapter_type)}
            >
              <span className="sd-label sd-mono">{adapter.adapter_type}</span>
              <div className="sd-file-chip-row">
                {adapter.capabilities.supports_views && (
                  <Badge tone="brand" dot={false}>
                    {viewCount} live view{viewCount === 1 ? "" : "s"}
                  </Badge>
                )}
                {adapter.capabilities.supports_outbound && <Badge dot={false}>Outbound</Badge>}
                {adapter.capabilities.supports_webhook_inbound && (
                  <Badge dot={false}>Webhooks</Badge>
                )}
                {adapter.capabilities.supports_stream_inbound && (
                  <Badge dot={false}>SSE Stream</Badge>
                )}
                {adapter.capabilities.supports_reconcile && <Badge dot={false}>Reconcile</Badge>}
              </div>
            </Button>
          );
        })}
      </div>
    </section>
  );
}

function buildRegistrationPayload(params: {
  targetName: string;
  adapterType: string;
  selectedPresetId: string | null;
  ledgerAuthority: LedgerAuthority;
  accountLabel: string;
  authKind: AuthKind;
  resolvedSecretRef: string;
  inboundMode: InboundMode;
  resolvedWhSecretRef: string;
  callPolicy: JsonObject;
  configValues: JsonObject;
  needsPinReview: boolean;
}) {
  const trimmedAccount = params.accountLabel.trim();
  const hasWebhookSecret = params.inboundMode === "webhook" && Boolean(params.resolvedWhSecretRef);
  return {
    name: params.targetName,
    adapter_type: params.adapterType,
    ...(params.selectedPresetId ? { preset_id: params.selectedPresetId } : {}),
    ledger_authority: params.ledgerAuthority,
    ...(trimmedAccount ? { target_binding: { account_label: trimmedAccount } } : {}),
    auth_kind: params.authKind,
    ...(params.resolvedSecretRef ? { secret_ref: params.resolvedSecretRef } : {}),
    inbound_mode: params.inboundMode,
    ...(hasWebhookSecret ? { webhook_secret_ref: params.resolvedWhSecretRef } : {}),
    ...(Object.keys(params.callPolicy).length > 0 ? { call_policy: params.callPolicy } : {}),
    config: params.configValues,
    auto_sync: !params.needsPinReview && params.authKind !== "oauth2",
  };
}

function AppConnectCredentialFields({
  authKind,
  inboundMode,
  secretRef,
  secretValue,
  webhookSecretRef,
  webhookSecretValue,
  suggestedSecretPlaceholder,
  suggestedWebhookPlaceholder,
  onSecretRefChange,
  onSecretValueChange,
  onInboundModeChange,
  onWebhookSecretRefChange,
  onWebhookSecretValueChange,
}: {
  authKind: AuthKind;
  inboundMode: InboundMode;
  secretRef: string;
  secretValue: string;
  webhookSecretRef: string;
  webhookSecretValue: string;
  suggestedSecretPlaceholder: string;
  suggestedWebhookPlaceholder: string;
  onSecretRefChange: (value: string) => void;
  onSecretValueChange: (value: string) => void;
  onInboundModeChange: (value: InboundMode) => void;
  onWebhookSecretRefChange: (value: string) => void;
  onWebhookSecretValueChange: (value: string) => void;
}) {
  return (
    <>
      {authKind !== "none" && (
        <div className="sd-radio-cards">
          <TextField
            id="app-conn-secret"
            label="Secret key name"
            placeholder={suggestedSecretPlaceholder}
            value={secretRef}
            onChange={(e) => onSecretRefChange(e.target.value)}
          />
          {authKind === "bearer" && (
            <TextField
              id="app-conn-secret-value"
              type="password"
              label="Secret value (write-only, optional)"
              placeholder="Stored directly in SecretStore; never echoed back"
              value={secretValue}
              onChange={(e) => onSecretValueChange(e.target.value)}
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
          onValueChange={(next) => {
            if (isInboundMode(next)) onInboundModeChange(next);
          }}
        />
        {inboundMode === "webhook" && (
          <TextField
            id="app-conn-wh-secret"
            label="Webhook signing secret name"
            placeholder={suggestedWebhookPlaceholder}
            value={webhookSecretRef}
            onChange={(e) => onWebhookSecretRefChange(e.target.value)}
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
          onChange={(e) => onWebhookSecretValueChange(e.target.value)}
        />
      )}
    </>
  );
}

function resolveSubmitLabel(busy: boolean, authKind: AuthKind): string {
  if (busy) return "Connecting…";
  return authKind === "oauth2" ? "Connect & Authorize OAuth" : "Connect app";
}

export function AppConnectPage() {
  const { connected, baseUrl, client, data, goBack, openAppView, refreshAll, pushToast } =
    useCompany();

  const [selectedPresetId, setSelectedPresetId] = useState<string | null>(null);
  const [connName, setConnName] = useState("");
  const [adapterType, setAdapterType] = useState("");
  const [ledgerAuthority, setLedgerAuthority] = useState<LedgerAuthority>("none");
  const [accountLabel, setAccountLabel] = useState("");
  const [authKind, setAuthKind] = useState<AuthKind>("none");
  const [secretRef, setSecretRef] = useState("");
  const [secretValue, setSecretValue] = useState("");
  const [inboundMode, setInboundMode] = useState<InboundMode>("none");
  const [webhookSecretRef, setWebhookSecretRef] = useState("");
  const [webhookSecretValue, setWebhookSecretValue] = useState("");
  const [allowedHosts, setAllowedHosts] = useState<string[]>([]);
  const [allowHttp, setAllowHttp] = useState(false);
  const [allowPrivateIps, setAllowPrivateIps] = useState(false);
  const [actionPolicies, setActionPolicies] = useState<JsonObject>({});
  const [configValues, setConfigValues] = useState<JsonObject>({});
  const [liveConfirmOpen, setLiveConfirmOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [pendingPinApproval, setPendingPinApproval] = useState<{
    name: string;
    pins: PendingPinEntry[];
  } | null>(null);

  const effectiveAdapterType = adapterType || data.catalog[0]?.adapter_type || "";
  const selectedPreset = data.catalogPresets.find((p) => p.preset_id === selectedPresetId) ?? null;
  const selectedAdapter =
    data.catalog.find((c) => c.adapter_type === effectiveAdapterType) ?? data.catalog[0] ?? null;
  const offline = !connected || !client;

  const applyPreset = (preset: ConnectorPresetManifest) => {
    setSelectedPresetId(preset.preset_id);
    setConnName(preset.preset_id);
    setAdapterType(preset.adapter_type);
    setLedgerAuthority(preset.default_ledger_authority ?? "none");
    setAccountLabel(preset.default_target_binding?.account_label ?? "");
    setAuthKind(preset.default_auth_kind);
    setInboundMode(preset.default_inbound_mode);
    setConfigValues({ ...(preset.default_config ?? {}) });
    const cp = preset.default_call_policy ?? {};
    setAllowedHosts(Array.isArray(cp.allowed_hosts) ? cp.allowed_hosts.map((h) => String(h)) : []);
    setAllowHttp(cp.allow_http === true);
    setAllowPrivateIps(cp.allow_private_ips === true);
    setActionPolicies(isJsonObject(cp.action_policies) ? { ...cp.action_policies } : {});
    const fields = Array.isArray(preset.auth_fields) ? preset.auth_fields : [];
    const primaryField = fields.find((f) => f.target === "secret_ref");
    const whField = fields.find((f) => f.target === "webhook_secret_ref");
    setSecretRef(primaryField?.suggested_key ?? "");
    setWebhookSecretRef(whField?.suggested_key ?? "");
    setSecretValue("");
    setWebhookSecretValue("");
    setPendingPinApproval(null);
  };

  const handleApprovePins = async () => {
    if (!client || !connected || !pendingPinApproval) return;
    setBusy(true);
    try {
      const targetName = pendingPinApproval.name;
      const expectedPins = Object.fromEntries(
        pendingPinApproval.pins.map((tool) => [tool.name, tool.sha256]),
      );
      const synced = await client.syncConnector(targetName, {
        approve: true,
        expected_pins: expectedPins,
      });
      pushToast(`Approved and pinned ${synced.actions.length} tool(s) for '${targetName}'.`);
      setPendingPinApproval(null);
      await refreshAll();
      openAppView(targetName, "__summary__");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not approve tool pins.");
    } finally {
      setBusy(false);
    }
  };

  const executeRegister = async () => {
    if (!client || !connected || !connName.trim() || !selectedAdapter) return;
    setBusy(true);
    try {
      const targetName = connName.trim();
      const { resolvedSecretRef, resolvedWhSecretRef } = await persistRegistrationSecrets({
        client,
        targetName,
        authKind,
        secretRef,
        secretValue,
        inboundMode,
        webhookSecretRef,
        webhookSecretValue,
        onClearSecretValue: () => setSecretValue(""),
        onClearWebhookSecretValue: () => setWebhookSecretValue(""),
      });

      const callPolicy = buildCallPolicy({
        allowedHosts,
        allowHttp,
        allowPrivateIps,
        actionPolicies,
      });
      const needsPinReview =
        Boolean(selectedAdapter.capabilities.supports_pinning) &&
        !hasPreconfiguredToolPins(configValues);

      await client.registerConnector(
        buildRegistrationPayload({
          targetName,
          adapterType: selectedAdapter.adapter_type,
          selectedPresetId,
          ledgerAuthority,
          accountLabel,
          authKind,
          resolvedSecretRef,
          inboundMode,
          resolvedWhSecretRef,
          callPolicy,
          configValues,
          needsPinReview,
        }),
      );

      await runPostRegisterFlow({
        client,
        baseUrl,
        targetName,
        authKind,
        ledgerAuthority,
        needsPinReview,
        selectedAdapter,
        pushToast,
        refreshAll,
        openAppView,
        onPendingPins: setPendingPinApproval,
      });
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not connect external app.");
    } finally {
      setBusy(false);
    }
  };

  const handleRegister = (e: FormEvent) => {
    e.preventDefault();
    if (offline || !connName.trim() || !selectedAdapter) return;
    if (ledgerAuthority === "authoritative") {
      setLiveConfirmOpen(true);
      return;
    }
    void executeRegister();
  };

  const suggestedSecretPlaceholder =
    selectedPreset?.auth_fields.find((f) => f.target === "secret_ref")?.suggested_key ||
    "e.g. github_pat or service_api_token";
  const suggestedWebhookPlaceholder =
    selectedPreset?.auth_fields.find((f) => f.target === "webhook_secret_ref")?.suggested_key ||
    "e.g. service_webhook_secret";
  const namePlaceholder = selectedPreset?.preset_id
    ? `e.g. ${selectedPreset.preset_id}`
    : "e.g. github, mcp_server, or custom_api";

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

      {pendingPinApproval && (
        <PendingPinApprovalCard
          pending={pendingPinApproval}
          disabled={offline || busy}
          onApprove={() => void handleApprovePins()}
        />
      )}

      <PresetCatalogSection
        presets={data.catalogPresets}
        selectedPresetId={selectedPresetId}
        onSelectPreset={applyPreset}
      />

      <AdapterCatalogSection
        catalog={data.catalog}
        selectedPresetId={selectedPresetId}
        selectedAdapterType={selectedAdapter?.adapter_type}
        onSelectAdapter={(nextType) => {
          setSelectedPresetId(null);
          setAdapterType(nextType);
          setConfigValues({});
          setActionPolicies({});
        }}
      />

      <form
        className={`sd-card-block ${styles.connectForm}`}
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
          placeholder={namePlaceholder}
          value={connName}
          onChange={(e) => setConnName(e.target.value)}
          required
        />

        <div className="sd-radio-cards">
          <Select
            id="app-conn-ledger-authority"
            label="Ledger authority"
            options={LEDGER_AUTHORITY_OPTIONS}
            value={ledgerAuthority}
            onValueChange={(next) => {
              if (isLedgerAuthority(next)) setLedgerAuthority(next);
            }}
          />
          <Select
            id="app-conn-auth"
            label="Authentication"
            options={AUTH_OPTIONS}
            value={authKind}
            onValueChange={(next) => {
              if (isAuthKind(next)) setAuthKind(next);
            }}
          />
        </div>

        <TextField
          id="app-conn-target-account"
          label="Target account / binding label (optional)"
          placeholder="e.g. acme-org, billing-prod, or workspace-staging"
          value={accountLabel}
          onChange={(e) => setAccountLabel(e.target.value)}
        />

        <AppConnectCredentialFields
          authKind={authKind}
          inboundMode={inboundMode}
          secretRef={secretRef}
          secretValue={secretValue}
          webhookSecretRef={webhookSecretRef}
          webhookSecretValue={webhookSecretValue}
          suggestedSecretPlaceholder={suggestedSecretPlaceholder}
          suggestedWebhookPlaceholder={suggestedWebhookPlaceholder}
          onSecretRefChange={setSecretRef}
          onSecretValueChange={setSecretValue}
          onInboundModeChange={setInboundMode}
          onWebhookSecretRefChange={setWebhookSecretRef}
          onWebhookSecretValueChange={setWebhookSecretValue}
        />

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

        {ledgerAuthority === "authoritative" && (
          <Notice tone="danger" title="Authoritative ledger safeguard (Readiness L5)">
            Authoritative connectors may emit Corporate General Ledger settlements and require
            Readiness L5 (or explicit Board override). External side-effect actions remain governed
            by per-action effect_class and company.external_effect_policy.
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
            disabled={offline || busy || !connName.trim() || !selectedAdapter}
          >
            {resolveSubmitLabel(busy, authKind)}
          </Button>
        </div>
      </form>

      <ConsequenceConfirmDialog
        open={liveConfirmOpen}
        onOpenChange={setLiveConfirmOpen}
        title={`Connect "${connName.trim()}" with authoritative ledger access?`}
        whatChanges={`Registers '${connName.trim()}' (${selectedAdapter?.adapter_type ?? ""}) with ledger_authority='authoritative', enabling Corporate General Ledger settlement eligibility (gated by Readiness L5).`}
        whatStaysUntouched="Existing connectors, employee policy grants, and company.external_effect_policy remain unchanged."
        confirmLabel="Connect authoritative app"
        tone="danger"
        requireHold
        onConfirm={executeRegister}
      />
    </div>
  );
}
