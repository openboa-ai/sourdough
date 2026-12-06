import { useState, type FormEvent } from "react";
import { IconButton } from "@openboa/yogurt/icon-button";
import { Notice } from "@openboa/yogurt/notice";
import { ProjectMark } from "@openboa/yogurt/project-mark";
import { validateControlPlaneUrl } from "../api/connection";
import { useCompany } from "../state/companyStore";
import { isDesktopWebView } from "../state/format";

/**
 * Calm single +Z studio folio directly on Z=0 ground (zero box-in-box nesting).
 */
export function ConnectionScreen() {
  const { baseUrl, connecting, connectionError, appearance, toggleAppearance, connect } =
    useCompany();
  const [urlInput, setUrlInput] = useState(baseUrl);
  const [tokenInput, setTokenInput] = useState("");
  const [localError, setLocalError] = useState<string | null>(null);

  const validation = validateControlPlaneUrl(urlInput);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const checked = validateControlPlaneUrl(urlInput);
    if (!checked.ok) {
      setLocalError(checked.error);
      return;
    }
    setLocalError(null);
    await connect(checked.normalizedUrl, tokenInput);
  };

  return (
    <div className="sd-center-page" data-desktop={isDesktopWebView() ? "true" : "false"}>
      <section className="sd-studio-folio" aria-label="Attach to Control Plane">
        <header className="sd-attention-top">
          <div className="sd-agent-identity">
            <ProjectMark project="sourdough" label="Sourdough" size={30} />
            <div className="sd-agent-title-block">
              <h1 className="sd-page-headline">Sourdough</h1>
              <span className="sd-muted-small">Always-On Autonomous Company Workspace</span>
            </div>
          </div>
          <IconButton
            icon={appearance === "dark" ? "sun" : "moon"}
            label={appearance === "dark" ? "Switch to light mode" : "Switch to dark mode"}
            emphasis="soft"
            onClick={toggleAppearance}
          />
        </header>

        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          <div className="sd-attention-top">
            <span className="sd-label">Attach to Control Plane</span>
            <span className="sd-runtime-chip">
              {validation.ok ? (validation.isLoopback ? "Local loopback" : "Remote HTTPS") : "Check URL"}
            </span>
          </div>
          <p className="sd-muted-small" style={{ margin: 0 }}>
            Your company runs independently 24/7. Closing this client never pauses or stops
            autonomous employees.
          </p>
        </div>

        <form
          onSubmit={(e) => void handleSubmit(e)}
          style={{ display: "flex", flexDirection: "column", gap: 14 }}
        >
          {(localError || connectionError) && (
            <Notice tone="danger" title="Connection failed">
              {localError ?? connectionError}
            </Notice>
          )}

          <div className="sd-studio-field">
            <label className="sd-label" htmlFor="sd-cp-url">
              Control Plane URL
            </label>
            <input
              id="sd-cp-url"
              type="text"
              className="sd-native-input sd-mono"
              placeholder="http://127.0.0.1:8080"
              value={urlInput}
              onChange={(e) => {
                setUrlInput(e.target.value);
                setLocalError(null);
              }}
            />
            <span
              className="sd-muted-small"
              style={
                !validation.ok && urlInput.trim()
                  ? { color: "var(--yg-danger)" }
                  : undefined
              }
            >
              {!validation.ok && urlInput.trim()
                ? validation.error
                : "Accepts only http://127.0.0.1:<port> or TLS https://<host>[:port]. Plaintext remote HTTP is blocked."}
            </span>
          </div>

          <div className="sd-studio-field">
            <label className="sd-label" htmlFor="sd-cp-token">
              Admin Bearer Token (optional for loopback)
            </label>
            <input
              id="sd-cp-token"
              type="password"
              className="sd-native-input"
              placeholder="Leave blank if SOURDOUGH_ADMIN_TOKEN is unset"
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
            />
            <span className="sd-muted-small">
              Held strictly in session memory and sent via Authorization header — never stored in
              URLs or repo files.
            </span>
          </div>

          <div className="sd-studio-actions">
            <button
              type="submit"
              className="sd-z-btn sd-z-btn-primary"
              disabled={!validation.ok || connecting}
            >
              {connecting ? "Attaching…" : "Attach to instance"}
            </button>
          </div>
        </form>
      </section>
    </div>
  );
}
