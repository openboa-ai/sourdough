import {
  Badge,
  Button,
  CodeBlock,
  DisclosureRow,
  Notice,
  Status,
  Textarea,
  TextField,
} from "@openboa/yogurt";
import { useMemo, useState } from "react";
import { AdminApiError } from "../../api/client";
import type {
  BackendHealthEntry,
  ConfigPatchPayload,
  ConfigSnapshot,
  JsonObject,
} from "../../api/types";
import { SchemaFormFields } from "../../components/SchemaFormFields";
import { useCompany } from "../../state/companyStore";
import styles from "./system.module.css";

const EMPTY_CONFIG: JsonObject = {};
const CONFLICT_MESSAGE =
  "Company settings changed on the server while you were editing. Compare your changes against the latest server configuration below.";

interface SettingsDraft {
  baseHash: string;
  configObj: JsonObject;
  configText: string;
  replacePaths: string[];
}

interface SavedSnapshotOverride {
  replacedHash: string;
  baseHash: string;
  config: JsonObject;
}

function parseJsonObject(raw: string): JsonObject | null {
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      return null;
    }
    const out: JsonObject = {};
    for (const [k, v] of Object.entries(parsed)) {
      out[k] = v;
    }
    return out;
  } catch {
    return null;
  }
}

function isBackendHealthEntry(value: unknown): value is BackendHealthEntry {
  return (
    typeof value === "object" &&
    value !== null &&
    "ok" in value &&
    typeof value.ok === "boolean" &&
    "backend" in value &&
    typeof value.backend === "string"
  );
}

function extractSecretKey(secretRef: string): string {
  const colonIdx = secretRef.indexOf(":");
  return colonIdx >= 0 ? secretRef.slice(colonIdx + 1) : secretRef;
}

function buildConfigPatchPayload(
  parsed: JsonObject,
  baseHash: string,
  replacePaths: string[],
): ConfigPatchPayload {
  return {
    patch: parsed,
    base_hash: baseHash,
    ...(replacePaths.length > 0 ? { replace_paths: replacePaths } : {}),
  };
}

function resolveActiveSnapshot(
  serverSnapshot: ConfigSnapshot | null,
  savedOverride: SavedSnapshotOverride | null,
): { config: JsonObject; baseHash: string | null } {
  if (savedOverride && serverSnapshot?.base_hash === savedOverride.replacedHash) {
    return { config: savedOverride.config, baseHash: savedOverride.baseHash };
  }
  return {
    config: serverSnapshot?.config ?? EMPTY_CONFIG,
    baseHash: serverSnapshot?.base_hash ?? null,
  };
}

function isConflictError(err: unknown): boolean {
  return err instanceof AdminApiError && err.status === 409;
}

function BackendHealthRack({
  healthEntries,
}: {
  healthEntries: ReadonlyArray<readonly [string, BackendHealthEntry]>;
}) {
  if (healthEntries.length === 0) return null;
  return (
    <section className="sd-diag-grid" aria-label="Control Plane backend health">
      {healthEntries.map(([name, info]) => (
        <div key={name} className="sd-diag-tile">
          <div className="sd-between sd-gap-6">
            <span className="sd-coord-cap">{name.replace(/_/g, " ")}</span>
            <Status tone={info.ok ? "success" : "danger"} />
          </div>
          <span className="sd-telemetry-val">{info.backend}</span>
          {!info.ok && info.detail && (
            <span className="sd-muted-small sd-text-danger">{info.detail}</span>
          )}
        </div>
      ))}
    </section>
  );
}

function SettingsConflictNotice({
  configConflict,
  configDraft,
  serverSnapshot,
  savingConfig,
  onReloadLatest,
  onApplyToLatest,
}: {
  configConflict: string | null;
  configDraft: string;
  serverSnapshot: ConfigSnapshot | null;
  savingConfig: boolean;
  onReloadLatest: () => void;
  onApplyToLatest: () => void;
}) {
  return (
    <Notice
      tone="warning"
      title="Settings changed while editing (409 CAS protection)"
      action={
        <div className="sd-section-actions">
          <Button type="button" emphasis="quiet" size="compact" onClick={onReloadLatest}>
            Reload latest
          </Button>
          <Button
            type="button"
            emphasis="filled"
            size="compact"
            disabled={savingConfig}
            onClick={onApplyToLatest}
          >
            Apply my edits to latest
          </Button>
        </div>
      }
    >
      <div className="sd-stack-10">
        <span>
          {configConflict ??
            "Newer settings were saved on the server. Review both snapshots before saving."}
        </span>
        {serverSnapshot && (
          <div className="sd-radio-cards">
            <div>
              <span className="sd-section-title">Your unsaved draft</span>
              <CodeBlock code={configDraft} language="json" />
            </div>
            <div>
              <span className="sd-section-title">
                Server latest ({serverSnapshot.base_hash.slice(0, 8)})
              </span>
              <CodeBlock code={JSON.stringify(serverSnapshot.config, null, 2)} language="json" />
            </div>
          </div>
        )}
      </div>
    </Notice>
  );
}

function CredentialsRotationSection({
  secretPresenceEntries,
  secretDrafts,
  rotatingKey,
  onDraftChange,
  onRotate,
}: {
  secretPresenceEntries: ReadonlyArray<readonly [string, boolean]>;
  secretDrafts: Record<string, string>;
  rotatingKey: string | null;
  onDraftChange: (ref: string, val: string) => void;
  onRotate: (ref: string) => void;
}) {
  if (secretPresenceEntries.length === 0) return null;
  return (
    <section className="sd-settings-section" aria-label="Provider credentials rotation">
      <header className="sd-settings-section-head">
        <div className="sd-attention-top">
          <span>Provider Credentials (Write-Only)</span>
          <span className="sd-muted-small">Values are never read back to the browser</span>
        </div>
      </header>
      {secretPresenceEntries.map(([ref, present]) => (
        <div key={ref} className={`sd-policy-rule-row ${styles.secretRow}`}>
          <div className="sd-row-10">
            <Status
              tone={present ? "success" : "danger"}
              label={present ? "Configured" : "Missing"}
            />
            <span className="sd-mono">{ref}</span>
          </div>
          <div className="sd-row-8">
            <TextField
              label={`New secret for ${ref}`}
              hiddenLabel
              type="password"
              size="compact"
              placeholder="Paste new token or JSON…"
              value={secretDrafts[ref] ?? ""}
              onChange={(e) => onDraftChange(ref, e.target.value)}
            />
            <Button
              type="button"
              size="compact"
              emphasis="soft"
              disabled={rotatingKey === ref}
              onClick={() => onRotate(ref)}
            >
              {rotatingKey === ref ? "Rotating…" : "Rotate"}
            </Button>
          </div>
        </div>
      ))}
    </section>
  );
}

export function SystemSettingsTab() {
  const { client, data, refreshAll, pushToast } = useCompany();

  const [draft, setDraft] = useState<SettingsDraft | null>(null);
  const [savedOverride, setSavedOverride] = useState<SavedSnapshotOverride | null>(null);
  const [configConflict, setConfigConflict] = useState<string | null>(null);
  const [savingConfig, setSavingConfig] = useState(false);
  const [secretDrafts, setSecretDrafts] = useState<Record<string, string>>({});
  const [rotatingKey, setRotatingKey] = useState<string | null>(null);

  const serverSnapshot = data.configSnapshot;
  const active = resolveActiveSnapshot(serverSnapshot, savedOverride);
  const isDirty = draft !== null;
  const configObj = draft?.configObj ?? active.config;
  const configDraft = useMemo(
    () => draft?.configText ?? (serverSnapshot ? JSON.stringify(active.config, null, 2) : ""),
    [draft?.configText, serverSnapshot, active.config],
  );
  const snapshotHash = serverSnapshot?.base_hash ?? null;
  const serverChangedWhileDirty = Boolean(
    draft && snapshotHash && draft.baseHash && snapshotHash !== draft.baseHash,
  );

  const secretPresenceEntries = useMemo(
    () => Object.entries(serverSnapshot?.secret_presence ?? {}),
    [serverSnapshot],
  );

  const healthEntries = useMemo(() => {
    const raw = serverSnapshot?.backend_health ?? {};
    const entries: Array<readonly [string, BackendHealthEntry]> = [];
    for (const [k, v] of Object.entries(raw)) {
      if (isBackendHealthEntry(v)) entries.push([k, v] as const);
    }
    return entries;
  }, [serverSnapshot]);

  const handleRotateSecret = async (secretRef: string) => {
    if (!client) return;
    const rawVal = (secretDrafts[secretRef] ?? "").trim();
    if (!rawVal) {
      pushToast("Enter a new credential value before rotating.");
      return;
    }
    const key = extractSecretKey(secretRef);
    setRotatingKey(secretRef);
    try {
      await client.putSecret(key, rawVal);
      setSecretDrafts((prev) => ({ ...prev, [secretRef]: "" }));
      pushToast(`Rotated credential for ${key}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not rotate credential.");
    } finally {
      setRotatingKey(null);
    }
  };

  const handleReloadLatestConfig = () => {
    setConfigConflict(null);
    setDraft(null);
    setSavedOverride(null);
    void refreshAll();
  };

  const handleSaveError = async (err: unknown) => {
    if (isConflictError(err)) {
      setConfigConflict(CONFLICT_MESSAGE);
      await refreshAll();
      return;
    }
    pushToast(err instanceof Error ? err.message : "Could not save settings.");
  };

  const handleSaveConfig = async (useLatestHash = false) => {
    if (!client || !serverSnapshot) return;
    setConfigConflict(null);
    const parsed = parseJsonObject(configDraft);
    if (!parsed) {
      pushToast("Settings JSON is invalid.");
      return;
    }
    const baseHash = useLatestHash
      ? serverSnapshot.base_hash
      : (draft?.baseHash ?? active.baseHash ?? serverSnapshot.base_hash);
    const payload = buildConfigPatchPayload(parsed, baseHash, draft?.replacePaths ?? []);

    setSavingConfig(true);
    try {
      const updated = await client.patchConfig(payload);
      setSavedOverride({
        replacedHash: serverSnapshot.base_hash,
        baseHash: updated.base_hash,
        config: updated.config,
      });
      setDraft(null);
      pushToast("Saved company settings.");
      await refreshAll();
    } catch (err) {
      await handleSaveError(err);
    } finally {
      setSavingConfig(false);
    }
  };

  const handleReplacePath = (path: string) => {
    setDraft((prev) => {
      const base: SettingsDraft = prev ?? {
        baseHash: active.baseHash ?? "",
        configObj: active.config,
        configText: JSON.stringify(active.config, null, 2),
        replacePaths: [],
      };
      return base.replacePaths.includes(path)
        ? base
        : { ...base, replacePaths: [...base.replacePaths, path] };
    });
  };

  const handleSchemaChange = (nextObj: JsonObject) => {
    setDraft((prev) => ({
      baseHash: prev?.baseHash ?? active.baseHash ?? "",
      configObj: nextObj,
      configText: JSON.stringify(nextObj, null, 2),
      replacePaths: prev?.replacePaths ?? [],
    }));
  };

  const handleRawJsonChange = (nextText: string) => {
    const parsed = parseJsonObject(nextText);
    setDraft((prev) => ({
      baseHash: prev?.baseHash ?? active.baseHash ?? "",
      configObj: parsed ?? prev?.configObj ?? active.config,
      configText: nextText,
      replacePaths: prev?.replacePaths ?? [],
    }));
  };

  const envOverrideKeys = Object.keys(serverSnapshot?.env_overrides ?? {});

  return (
    <div className="sd-system-inner">
      <div className="sd-between-start sd-gap-12 sd-wrap">
        <div>
          <h2 className="sd-md-h2 sd-m-0">General &amp; Runtime Settings</h2>
          <p className="sd-muted-small sd-mt-4">
            Schema-validated company configuration protected by optimistic version hashes.
          </p>
        </div>
        {active.baseHash && <Badge dot={false}>CAS · {active.baseHash.slice(0, 8)}</Badge>}
      </div>

      {/* Hardware-Grade Subsystem Diagnostic Rack */}
      <BackendHealthRack healthEntries={healthEntries} />

      {(configConflict || serverChangedWhileDirty) && (
        <SettingsConflictNotice
          configConflict={configConflict}
          configDraft={configDraft}
          serverSnapshot={serverSnapshot}
          savingConfig={savingConfig}
          onReloadLatest={handleReloadLatestConfig}
          onApplyToLatest={() => void handleSaveConfig(true)}
        />
      )}

      <CredentialsRotationSection
        secretPresenceEntries={secretPresenceEntries}
        secretDrafts={secretDrafts}
        rotatingKey={rotatingKey}
        onDraftChange={(ref, val) => setSecretDrafts((prev) => ({ ...prev, [ref]: val }))}
        onRotate={(ref) => void handleRotateSecret(ref)}
      />

      {envOverrideKeys.length > 0 && (
        <Notice tone="brand" title="Environment overrides active">
          Locked by host environment: {envOverrideKeys.join(", ")}.
        </Notice>
      )}

      {serverSnapshot?.json_schema && (
        <SchemaFormFields
          schema={serverSnapshot.json_schema}
          values={configObj}
          envOverrides={serverSnapshot.env_overrides}
          onReplacePath={handleReplacePath}
          onChange={handleSchemaChange}
        />
      )}

      <DisclosureRow label="Advanced JSON configuration">
        <div className="sd-pt-10">
          <Textarea
            label="Raw configuration JSON"
            hiddenLabel
            className="sd-mono"
            rows={12}
            value={configDraft}
            onChange={(e) => handleRawJsonChange(e.target.value)}
          />
        </div>
      </DisclosureRow>

      {/* Sticky Dirty Save Bar */}
      {isDirty && (
        <section className="sd-sticky-save-bar" aria-label="Unsaved settings actions">
          <Status tone="warning" label="You have unsaved configuration changes" />
          <div className="sd-section-actions">
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              onClick={handleReloadLatestConfig}
            >
              Discard changes
            </Button>
            <Button
              type="button"
              emphasis="filled"
              size="compact"
              disabled={savingConfig}
              onClick={() => void handleSaveConfig(false)}
            >
              {savingConfig ? "Saving…" : "Save settings"}
            </Button>
          </div>
        </section>
      )}
    </div>
  );
}
