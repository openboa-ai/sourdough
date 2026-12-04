import { useState, type FormEvent } from "react";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { IconButton } from "@openboa/yogurt/icon-button";
import { Card } from "@openboa/yogurt/card";
import { Heading } from "@openboa/yogurt/heading";
import { Inline } from "@openboa/yogurt/inline";
import { Notice } from "@openboa/yogurt/notice";
import { ProjectMark } from "@openboa/yogurt/project-mark";
import { Stack } from "@openboa/yogurt/stack";
import { Text } from "@openboa/yogurt/text";
import { TextField } from "@openboa/yogurt/text-field";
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
      <div className="sd-center-card">
        <Stack gap={16}>
          <Inline justify="between" align="center">
            <Inline gap={12} align="center">
              <ProjectMark project="sourdough" label="Sourdough" size={32} />
              <Stack gap={2}>
                <Heading level={2}>Sourdough Board</Heading>
                <Text variant="meta">Always-On Autonomous Company Workspace</Text>
              </Stack>
            </Inline>
            <IconButton
              icon={appearance === "dark" ? "sun" : "moon"}
              label={appearance === "dark" ? "Switch to light mode" : "Switch to dark mode"}
              emphasis="soft"
              onClick={toggleAppearance}
            />
          </Inline>

          <Card
            title="Attach to Control Plane"
            description="Your company runs independently 24/7. Closing this client never pauses or stops autonomous employees."
            headerAction={
              <Badge tone={validation.ok ? (validation.isLoopback ? "neutral" : "brand") : "warning"} dot={false}>
                {validation.ok ? (validation.isLoopback ? "Local loopback" : "Remote HTTPS") : "Check URL"}
              </Badge>
            }
          >
            <form onSubmit={(e) => void handleSubmit(e)}>
              <Stack gap={16}>
                {(localError || connectionError) && (
                  <Notice tone="danger" title="Connection failed">
                    {localError ?? connectionError}
                  </Notice>
                )}

                <TextField
                  label="Control Plane URL"
                  placeholder="http://127.0.0.1:8080"
                  help="Accepts only http://127.0.0.1:<port> or TLS https://<host>[:port]. Plaintext remote HTTP is blocked."
                  value={urlInput}
                  error={!validation.ok && urlInput.trim() ? validation.error : undefined}
                  onChange={(e) => {
                    setUrlInput(e.target.value);
                    setLocalError(null);
                  }}
                />

                <TextField
                  label="Admin Bearer Token (optional for loopback)"
                  type="password"
                  placeholder="Leave blank if SOURDOUGH_ADMIN_TOKEN is unset"
                  help="Held strictly in session memory and sent via Authorization header — never stored in URLs or repo files."
                  value={tokenInput}
                  onChange={(e) => setTokenInput(e.target.value)}
                />

                <Inline justify="end" gap={8}>
                  <Button
                    type="submit"
                    tone="brand"
                    emphasis="filled"
                    pending={connecting}
                    pendingLabel="Attaching"
                    disabled={!validation.ok}
                  >
                    Attach to instance
                  </Button>
                </Inline>
              </Stack>
            </form>
          </Card>
        </Stack>
      </div>
    </div>
  );
}
