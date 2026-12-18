import { Button, Card, Notice, Stack, Text, TextField } from "@openboa/yogurt";
import { type FormEvent, useState } from "react";

interface ConnectPanelProps {
  readonly errorMessage: string | null;
  readonly busy: boolean;
  readonly onConnect: (token: string) => void;
}

/** In-memory Control Plane Bearer token entry bound to the loopback proxy. */
export function ConnectPanel({ errorMessage, busy, onConnect }: ConnectPanelProps) {
  const [draftToken, setDraftToken] = useState("");

  function handleSubmit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const cleaned = draftToken.trim();
    if (cleaned.length > 0) {
      onConnect(cleaned);
    }
  }

  return (
    <div className="sd-connect-wrap">
      <Card
        title="Connect to Sourdough Control Plane"
        description="Provide the loopback host.token created by sourdough up. Held in browser memory only and cleared on reload or sign out."
      >
        <form onSubmit={handleSubmit}>
          <Stack gap={16}>
            {errorMessage !== null && (
              <Notice title="Connection required" tone="warning">
                {errorMessage}
              </Notice>
            )}
            <TextField
              id="sd-host-token"
              label="Host Bearer token"
              type="password"
              autoComplete="off"
              placeholder="Paste contents of <company_dir>/host.token"
              value={draftToken}
              onChange={(event) => {
                setDraftToken(event.currentTarget.value);
              }}
              help="Requests proxy strictly to loopback http://127.0.0.1 and never place tokens in URLs."
            />
            <div className="sd-dialog-actions">
              <Button type="submit" tone="brand" pending={busy} disabled={draftToken.trim() === ""}>
                Connect to Briefing
              </Button>
            </div>
            <Text variant="meta">
              Never written to browser storage, cookies, or proxy configuration.
            </Text>
          </Stack>
        </form>
      </Card>
    </div>
  );
}
