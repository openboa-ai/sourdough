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
import { useEffect, useMemo, useState } from "react";
import { AdminApiError } from "../../api/client";
import type { BackendHealthEntry } from "../../api/types";
import { SchemaFormFields } from "../../components/SchemaFormFields";
import { useCompany } from "../../state/companyStore";

export function SystemSettingsTab() {
  const { client, data, refreshAll, pushToast } = useCompany();

  const [configObj, setConfigObj] = useState<Record<string, unknown>>({});
  const [configDraft, setConfigDraft] = useState("");
  const [draftBaseHash, setDraftBaseHash] = useState<string | null>(null);
  const [replacePaths, setReplacePaths] = useState<string[]>([]);
  const [isDirty, setIsDirty] = useState(false);
  const [configConflict, setConfigConflict] = useState<string | null>(null);
  const [savingConfig, setSavingConfig] = useState(false);
  const [secretDrafts, setSecretDrafts] = useState<Record<string, string>>({});
  const [rotatingKey, setRotatingKey] = useState<string | null>(null);

  const secretPresenceEntries = useMemo(
    () => Object.entries(data.configSnapshot?.secret_presence ?? {}),
    [data.configSnapshot],
  );

  const handleRotateSecret = async (secretRef: string) => {
    if (!client) return;
    const rawVal = (secretDrafts[secretRef] ?? "").trim();
    if (!rawVal) {
      pushToast("Enter a new credential value before rotating.");
      return;
    }
    const key = secretRef.includes(":") ? secretRef.split(":", 2)[1] : secretRef;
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

  const snapshotHash = data.configSnapshot?.base_hash ?? null;
  const serverChangedWhileDirty = Boolean(
    isDirty && snapshotHash && draftBaseHash && snapshotHash !== draftBaseHash,
  );

  useEffect(() => {
    if (!data.configSnapshot) return;
    if (draftBaseHash === null || (!isDirty && data.configSnapshot.base_hash !== draftBaseHash)) {
      setConfigObj(data.configSnapshot.config);
      setConfigDraft(JSON.stringify(data.configSnapshot.config, null, 2));
      setDraftBaseHash(data.configSnapshot.base_hash);
      setReplacePaths([]);
      setIsDirty(false);
    }
  }, [data.configSnapshot, draftBaseHash, isDirty]);

  const handleReloadLatestConfig = () => {
    setConfigConflict(null);
    if (data.configSnapshot) {
      setConfigObj(data.configSnapshot.config);
      setConfigDraft(JSON.stringify(data.configSnapshot.config, null, 2));
      setDraftBaseHash(data.configSnapshot.base_hash);
    }
    setReplacePaths([]);
    setIsDirty(false);
    void refreshAll();
  };

  const handleSaveConfig = async (useLatestHash = false) => {
    if (!client || !data.configSnapshot) return;
    setConfigConflict(null);
    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(configDraft) as Record<string, unknown>;
    } catch {
      pushToast("Settings JSON is invalid.");
      return;
    }
    setSavingConfig(true);
    try {
      const updated = await client.patchConfig({
        patch: parsed,
        base_hash: useLatestHash
          ? data.configSnapshot.base_hash
          : (draftBaseHash ?? data.configSnapshot.base_hash),
        replace_paths: replacePaths.length > 0 ? replacePaths : undefined,
      });
      setConfigObj(updated.config);
      setConfigDraft(JSON.stringify(updated.config, null, 2));
      setDraftBaseHash(updated.base_hash);
      setReplacePaths([]);
      setIsDirty(false);
      pushToast("Saved company settings.");
      await refreshAll();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        setConfigConflict(
          "Company settings changed on the server while you were editing. Compare your changes against the latest server configuration below.",
        );
        await refreshAll();
      } else {
        pushToast(err instanceof Error ? err.message : "Could not save settings.");
      }
    } finally {
      setSavingConfig(false);
    }
  };

  const healthEntries = useMemo(() => {
    const raw = data.configSnapshot?.backend_health ?? {};
    return Object.entries(raw)
      .filter(([, v]) => v && typeof v === "object" && "ok" in (v as Record<string, unknown>))
      .map(([k, v]) => [k, v as BackendHealthEntry] as const);
  }, [data.configSnapshot]);

  return (
    <div className="sd-system-inner">
      <div
        style={{
          display: "flex",
          alignItems: "flex-start",
          justifyContent: "space-between",
          gap: 12,
          flexWrap: "wrap",
        }}
      >
        <div>
          <h2 className="sd-md-h2" style={{ margin: 0 }}>
            General &amp; Runtime Settings
          </h2>
          <p className="sd-muted-small" style={{ marginTop: 4 }}>
            Schema-validated company configuration protected by optimistic version hashes.
          </p>
        </div>
        {data.configSnapshot?.base_hash && (
          <Badge dot={false}>CAS · {data.configSnapshot.base_hash.slice(0, 8)}</Badge>
        )}
      </div>

      {/* Hardware-Grade Subsystem Diagnostic Rack */}
      {healthEntries.length > 0 && (
        <div className="sd-diag-grid" aria-label="Control Plane backend health">
          {healthEntries.map(([name, info]) => (
            <div key={name} className="sd-diag-tile">
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 6,
                }}
              >
                <span className="sd-coord-cap">{name.replace(/_/g, " ")}</span>
                <Status tone={info.ok ? "success" : "danger"} />
              </div>
              <span className="sd-telemetry-val">{info.backend}</span>
              {!info.ok && info.detail && (
                <span className="sd-muted-small" style={{ color: "var(--yg-danger)" }}>
                  {info.detail}
                </span>
              )}
            </div>
          ))}
        </div>
      )}

      {(configConflict || serverChangedWhileDirty) && (
        <Notice
          tone="warning"
          title="Settings changed while editing (409 CAS protection)"
          action={
            <div className="sd-section-actions">
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={handleReloadLatestConfig}
              >
                Reload latest
              </Button>
              <Button
                type="button"
                emphasis="filled"
                size="compact"
                disabled={savingConfig}
                onClick={() => void handleSaveConfig(true)}
              >
                Apply my edits to latest
              </Button>
            </div>
          }
        >
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            <span>
              {configConflict ??
                "Newer settings were saved on the server. Review both snapshots before saving."}
            </span>
            {data.configSnapshot && (
              <div className="sd-radio-cards">
                <div>
                  <span className="sd-section-title">Your unsaved draft</span>
                  <CodeBlock code={configDraft} language="json" />
                </div>
                <div>
                  <span className="sd-section-title">
                    Server latest ({data.configSnapshot.base_hash.slice(0, 8)})
                  </span>
                  <CodeBlock
                    code={JSON.stringify(data.configSnapshot.config, null, 2)}
                    language="json"
                  />
                </div>
              </div>
            )}
          </div>
        </Notice>
      )}

      {secretPresenceEntries.length > 0 && (
        <div className="sd-settings-section" aria-label="Provider credentials rotation">
          <header className="sd-settings-section-head">
            <div className="sd-attention-top">
              <span>Provider Credentials (Write-Only)</span>
              <span className="sd-muted-small">Values are never read back to the browser</span>
            </div>
          </header>
          {secretPresenceEntries.map(([ref, present]) => (
            <div
              key={ref}
              className="sd-policy-rule-row"
              style={{
                justifyContent: "space-between",
                padding: "10px 14px",
                gap: 12,
                flexWrap: "wrap",
              }}
            >
              <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                <Status
                  tone={present ? "success" : "danger"}
                  label={present ? "Configured" : "Missing"}
                />
                <span className="sd-mono">{ref}</span>
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <TextField
                  label={`New secret for ${ref}`}
                  hiddenLabel
                  type="password"
                  size="compact"
                  placeholder="Paste new token or JSON…"
                  value={secretDrafts[ref] ?? ""}
                  onChange={(e) => setSecretDrafts((prev) => ({ ...prev, [ref]: e.target.value }))}
                />
                <Button
                  type="button"
                  size="compact"
                  emphasis="soft"
                  disabled={rotatingKey === ref}
                  onClick={() => void handleRotateSecret(ref)}
                >
                  {rotatingKey === ref ? "Rotating…" : "Rotate"}
                </Button>
              </div>
            </div>
          ))}
        </div>
      )}

      {data.configSnapshot && Object.keys(data.configSnapshot.env_overrides ?? {}).length > 0 && (
        <Notice tone="brand" title="Environment overrides active">
          Locked by host environment:{" "}
          {Object.keys(data.configSnapshot.env_overrides ?? {}).join(", ")}.
        </Notice>
      )}

      {data.configSnapshot?.json_schema && (
        <SchemaFormFields
          schema={data.configSnapshot.json_schema}
          values={configObj}
          envOverrides={data.configSnapshot.env_overrides}
          onReplacePath={(p) => setReplacePaths((prev) => (prev.includes(p) ? prev : [...prev, p]))}
          onChange={(nextObj) => {
            setConfigObj(nextObj);
            setConfigDraft(JSON.stringify(nextObj, null, 2));
            setIsDirty(true);
          }}
        />
      )}

      <DisclosureRow label="Advanced JSON configuration">
        <div style={{ paddingBlockStart: 10 }}>
          <Textarea
            label="Raw configuration JSON"
            hiddenLabel
            className="sd-mono"
            rows={12}
            value={configDraft}
            onChange={(e) => {
              setConfigDraft(e.target.value);
              setIsDirty(true);
              try {
                setConfigObj(JSON.parse(e.target.value) as Record<string, unknown>);
              } catch {
                // Allow in-progress editing
              }
            }}
          />
        </div>
      </DisclosureRow>

      {/* Sticky Dirty Save Bar */}
      {isDirty && (
        <div className="sd-sticky-save-bar" role="region" aria-label="Unsaved settings actions">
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
        </div>
      )}
    </div>
  );
}
