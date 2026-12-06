import { useEffect, useMemo, useState } from "react";
import { CodeBlock, DisclosureRow, Notice } from "@openboa/yogurt";
import { AdminApiError } from "../../api/client";
import type { BackendHealthEntry } from "../../api/types";
import { SchemaFormFields } from "../../external/SchemaFormFields";
import { useCompany } from "../../state/companyStore";
import { StatusDot } from "../../ui/StatusDot";

export function SystemSettingsTab() {
  const { client, data, refreshAll, pushToast } = useCompany();

  const [configObj, setConfigObj] = useState<Record<string, unknown>>({});
  const [configDraft, setConfigDraft] = useState("");
  const [draftBaseHash, setDraftBaseHash] = useState<string | null>(null);
  const [replacePaths, setReplacePaths] = useState<string[]>([]);
  const [isDirty, setIsDirty] = useState(false);
  const [configConflict, setConfigConflict] = useState<string | null>(null);
  const [savingConfig, setSavingConfig] = useState(false);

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
          : draftBaseHash ?? data.configSnapshot.base_hash,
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
      <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 12, flexWrap: "wrap" }}>
        <div>
          <h2 className="sd-md-h2" style={{ margin: 0 }}>
            General &amp; Runtime Settings
          </h2>
          <p className="sd-muted-small" style={{ marginTop: 4 }}>
            Schema-validated company configuration protected by optimistic version hashes.
          </p>
        </div>
        {data.configSnapshot?.base_hash && (
          <span className="sd-runtime-chip">
            CAS · {data.configSnapshot.base_hash.slice(0, 8)}
          </span>
        )}
      </div>

      {/* Hardware-Grade Subsystem Diagnostic Rack */}
      {healthEntries.length > 0 && (
        <div className="sd-diag-grid" aria-label="Control Plane backend health">
          {healthEntries.map(([name, info]) => (
            <div key={name} className="sd-diag-tile">
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
                <span className="sd-coord-cap">{name.replace(/_/g, " ")}</span>
                <StatusDot tone={info.ok ? "success" : "danger"} pulse={info.ok} />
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
              <button
                type="button"
                className="sd-mini-btn"
                onClick={handleReloadLatestConfig}
              >
                Reload latest
              </button>
              <button
                type="button"
                className="sd-mini-btn"
                data-tone="brand"
                disabled={savingConfig}
                onClick={() => void handleSaveConfig(true)}
              >
                Apply my edits to latest
              </button>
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

      {data.configSnapshot && Object.keys(data.configSnapshot.env_overrides).length > 0 && (
        <Notice tone="brand" title="Environment overrides active">
          Locked by host environment: {Object.keys(data.configSnapshot.env_overrides).join(", ")}.
        </Notice>
      )}

      {data.configSnapshot?.json_schema && (
        <SchemaFormFields
          schema={data.configSnapshot.json_schema}
          values={configObj}
          envOverrides={data.configSnapshot.env_overrides}
          onReplacePath={(p) =>
            setReplacePaths((prev) => (prev.includes(p) ? prev : [...prev, p]))
          }
          onChange={(nextObj) => {
            setConfigObj(nextObj);
            setConfigDraft(JSON.stringify(nextObj, null, 2));
            setIsDirty(true);
          }}
        />
      )}

      <DisclosureRow label="Advanced JSON configuration">
        <div style={{ paddingBlockStart: 10 }}>
          <textarea
            aria-label="Raw configuration JSON"
            className="sd-native-textarea sd-mono"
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
          <StatusDot tone="warning" label="You have unsaved configuration changes" />
          <div className="sd-section-actions">
            <button
              type="button"
              className="sd-mini-btn"
              onClick={handleReloadLatestConfig}
            >
              Discard changes
            </button>
            <button
              type="button"
              className="sd-mini-btn"
              data-tone="brand"
              disabled={savingConfig}
              onClick={() => void handleSaveConfig(false)}
            >
              {savingConfig ? "Saving…" : "Save settings"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
