import { Badge, Button, IconButton, Notice, ProjectMark, TextField } from "@openboa/yogurt";
import { type FormEvent, useState } from "react";
import { validateControlPlaneUrl } from "../api/connection";
import { useCompany } from "../state/companyStore";
import { isDesktopWebView } from "../state/format";

type UrlValidationResult = ReturnType<typeof validateControlPlaneUrl>;

const URL_HELP_TEXT =
  "Accepts only http://127.0.0.1:<port> or TLS https://<host>[:port]. Plaintext remote HTTP is blocked.";

function urlBadgeLabel(validation: UrlValidationResult): string {
  if (!validation.ok) return "Check URL";
  return validation.isLoopback ? "Local loopback" : "Remote HTTPS";
}

function urlFieldHint(
  validation: UrlValidationResult,
  urlInput: string,
): { error: string } | { help: string } {
  if (!validation.ok && urlInput.trim()) {
    return { error: validation.error };
  }
  return { help: URL_HELP_TEXT };
}

export function ConnectionScreen() {
  const { baseUrl, connecting, connectionError, appearance, toggleAppearance, connect } =
    useCompany();
  const [urlInput, setUrlInput] = useState(baseUrl);
  const [tokenInput, setTokenInput] = useState("");
  const [localError, setLocalError] = useState<string | null>(null);

  const validation = validateControlPlaneUrl(urlInput);
  const urlMessaging = urlFieldHint(validation, urlInput);
  const displayError = localError ?? connectionError;
  const isDark = appearance === "dark";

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
            icon={isDark ? "sun" : "moon"}
            label={isDark ? "Switch to light mode" : "Switch to dark mode"}
            emphasis="soft"
            onClick={toggleAppearance}
          />
        </header>

        <div className="sd-stack-4">
          <div className="sd-attention-top">
            <span className="sd-label">Attach to Control Plane</span>
            <Badge tone={validation.ok ? "neutral" : "warning"} dot={false}>
              {urlBadgeLabel(validation)}
            </Badge>
          </div>
          <p className="sd-muted-small sd-m-0">
            Your company runs independently 24/7. Closing this client never pauses or stops
            autonomous employees.
          </p>
        </div>

        <form onSubmit={(e) => void handleSubmit(e)} className="sd-stack-14">
          {displayError && (
            <Notice tone="danger" title="Connection failed">
              {displayError}
            </Notice>
          )}

          <TextField
            id="sd-cp-url"
            label="Control Plane URL"
            placeholder="http://127.0.0.1:8080"
            value={urlInput}
            {...urlMessaging}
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
