import { Badge, Button, IconButton, Notice, ProjectMark, TextField } from "@openboa/yogurt";
import { type FormEvent, useState } from "react";
import { validateControlPlaneUrl } from "../api/connection";
import { useCompany } from "../state/companyStore";
import { isDesktopWebView } from "../state/format";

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
            <Badge tone={validation.ok ? "neutral" : "warning"} dot={false}>
              {validation.ok
                ? validation.isLoopback
                  ? "Local loopback"
                  : "Remote HTTPS"
                : "Check URL"}
            </Badge>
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

          <TextField
            id="sd-cp-url"
            label="Control Plane URL"
            placeholder="http://127.0.0.1:8080"
            value={urlInput}
            error={!validation.ok && urlInput.trim() ? validation.error : undefined}
            help={
              validation.ok || !urlInput.trim()
                ? "Accepts only http://127.0.0.1:<port> or TLS https://<host>[:port]. Plaintext remote HTTP is blocked."
                : undefined
            }
            onChange={(e) => {
              setUrlInput(e.target.value);
              setLocalError(null);
            }}
          />

          <TextField
            id="sd-cp-token"
            label="Admin Bearer Token (optional for loopback)"
            type="password"
            placeholder="Leave blank if SOURDOUGH_ADMIN_TOKEN is unset"
            help="Held strictly in session memory and sent via Authorization header — never stored in URLs or repo files."
            value={tokenInput}
            onChange={(e) => setTokenInput(e.target.value)}
          />

          <div className="sd-studio-actions">
            <Button
              type="submit"
              emphasis="filled"
              tone="brand"
              pending={connecting}
              disabled={!validation.ok || connecting}
            >
              {connecting ? "Attaching…" : "Attach to instance"}
            </Button>
          </div>
        </form>
      </section>
    </div>
  );
}
