import {
  type Appearance,
  Badge,
  Button,
  SegmentedControl,
  Spinner,
  Text,
  Yogurt,
} from "@openboa/yogurt";
import { HonestRealityTray } from "@openboa/yogurt/agent-kit";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  ControlPlaneError,
  fetchBriefing,
  pauseCompany,
  resolveProposal,
  resumeCompany,
} from "../api/client";
import type { BriefingSnapshot, ProposalRecord, ResolveProposalInput } from "../api/types";
import { ConnectPanel } from "../features/auth/connect-panel";
import { BriefingScreen } from "../features/briefing/briefing-screen";
import { AppErrorBoundary } from "../shared/error-boundary";

function isAuthError(error: unknown): boolean {
  return error instanceof ControlPlaneError && (error.status === 401 || error.status === 403);
}

function errorMessageOf(error: unknown, fallback: string): string {
  return error instanceof Error && error.message.trim().length > 0 ? error.message : fallback;
}

/** Root Sourdough Founder Briefing application scoped inside `@openboa/yogurt`. */
export function App() {
  const [appearance, setAppearance] = useState<Appearance>("auto");
  const [token, setToken] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [briefing, setBriefing] = useState<BriefingSnapshot | null>(null);
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);

  const tokenRef = useRef<string | null>(null);
  const activeControllerRef = useRef<AbortController | null>(null);
  const sessionSeqRef = useRef(0);
  const readSeqRef = useRef(0);

  const abortActiveRead = useCallback((): void => {
    readSeqRef.current += 1;
    activeControllerRef.current?.abort();
    activeControllerRef.current = null;
    setLoading(false);
  }, []);

  const clearAuthSession = useCallback((): void => {
    sessionSeqRef.current += 1;
    abortActiveRead();
    tokenRef.current = null;
    setToken(null);
    setBriefing(null);
    setLastSyncedAt(null);
  }, [abortActiveRead]);

  const reportError = useCallback(
    (err: unknown, fallback: string): void => {
      if (isAuthError(err)) {
        clearAuthSession();
        setSyncError(errorMessageOf(err, "Authentication required."));
        return;
      }
      setSyncError(errorMessageOf(err, fallback));
    },
    [clearAuthSession],
  );

  const syncAll = useCallback(
    async (activeToken: string): Promise<void> => {
      if (tokenRef.current !== activeToken) {
        return;
      }
      activeControllerRef.current?.abort();
      const controller = new AbortController();
      activeControllerRef.current = controller;
      const sessionSeq = sessionSeqRef.current;
      const readSeq = ++readSeqRef.current;
      const isCurrent = (): boolean =>
        !controller.signal.aborted &&
        readSeq === readSeqRef.current &&
        sessionSeq === sessionSeqRef.current &&
        tokenRef.current === activeToken;

      setLoading(true);
      try {
        const nextBriefing = await fetchBriefing(activeToken, controller.signal);
        if (!isCurrent()) {
          return;
        }
        setBriefing(nextBriefing);
        setLastSyncedAt(new Date().toISOString());
        setSyncError(null);
      } catch (err: unknown) {
        if (isCurrent()) {
          reportError(err, "Control Plane unreachable.");
        }
      } finally {
        if (isCurrent()) {
          setLoading(false);
        }
      }
    },
    [reportError],
  );

  useEffect(() => {
    return () => {
      sessionSeqRef.current += 1;
      readSeqRef.current += 1;
      activeControllerRef.current?.abort();
      activeControllerRef.current = null;
    };
  }, []);

  function handleConnect(nextToken: string): void {
    sessionSeqRef.current += 1;
    tokenRef.current = nextToken;
    setToken(nextToken);
    setSyncError(null);
    void syncAll(nextToken);
  }

  function handleDisconnect(): void {
    clearAuthSession();
    setSyncError(null);
  }

  async function runCompanyMutation(
    action: (activeToken: string) => Promise<void>,
    fallbackMessage: string,
  ): Promise<void> {
    const activeToken = tokenRef.current;
    if (activeToken === null) {
      return;
    }
    const sessionSeq = sessionSeqRef.current;
    abortActiveRead();
    try {
      await action(activeToken);
      if (sessionSeq !== sessionSeqRef.current || tokenRef.current !== activeToken) {
        return;
      }
      await syncAll(activeToken);
    } catch (err: unknown) {
      if (sessionSeq === sessionSeqRef.current && tokenRef.current === activeToken) {
        abortActiveRead();
        reportError(err, fallbackMessage);
      }
    }
  }

  async function handlePause(reason: string): Promise<void> {
    await runCompanyMutation((t) => pauseCompany(t, reason), "Failed to pause company.");
  }

  async function handleResume(): Promise<void> {
    await runCompanyMutation((t) => resumeCompany(t), "Failed to resume company.");
  }

  async function handleResolveProposal(
    proposalId: string,
    input: ResolveProposalInput,
  ): Promise<ProposalRecord> {
    const activeToken = tokenRef.current;
    if (activeToken === null) {
      throw new Error("Not connected to Control Plane.");
    }
    const sessionSeq = sessionSeqRef.current;
    const isSameSession = (): boolean =>
      sessionSeq === sessionSeqRef.current && tokenRef.current === activeToken;
    abortActiveRead();
    try {
      const updated = await resolveProposal(activeToken, proposalId, input);
      if (isSameSession()) {
        await syncAll(activeToken);
      }
      return updated;
    } catch (err: unknown) {
      if (isSameSession()) {
        if (isAuthError(err)) {
          reportError(err, "Authentication required.");
        } else {
          await syncAll(activeToken);
        }
      }
      throw err;
    }
  }

  return (
    <Yogurt
      appearance={appearance}
      material="neutral"
      density="default"
      contrast="standard"
      marketConvention="western"
      className="sd-root"
    >
      <AppErrorBoundary>
        <main className="sd-shell">
          <nav className="sd-topbar" aria-label="Briefing controls">
            <div className="sd-topbar-brand">
              <Text variant="label">Sourdough</Text>
              <Badge tone="neutral">Control Plane</Badge>
            </div>
            <div className="sd-topbar-controls">
              <SegmentedControl
                label="Appearance"
                size="compact"
                value={appearance}
                onValueChange={(next) => {
                  if (next === "auto" || next === "light" || next === "dark") {
                    setAppearance(next);
                  }
                }}
                options={[
                  { id: "auto", label: "Auto" },
                  { id: "light", label: "Day" },
                  { id: "dark", label: "Night" },
                ]}
              />
              {token !== null && (
                <Button emphasis="quiet" size="compact" onClick={handleDisconnect}>
                  Sign out
                </Button>
              )}
            </div>
          </nav>

          {token === null ? (
            <ConnectPanel errorMessage={syncError} busy={loading} onConnect={handleConnect} />
          ) : loading && briefing === null ? (
            <Spinner label="Loading Founder Briefing" />
          ) : briefing === null ? (
            <HonestRealityTray
              title="Unable to load Founder Briefing"
              reason={syncError ?? "Control Plane did not return a briefing snapshot."}
              tone="stale"
              retryLabel="Retry"
              onRetry={() => {
                void syncAll(token);
              }}
            />
          ) : (
            <BriefingScreen
              briefing={briefing}
              lastSyncedAt={lastSyncedAt}
              syncError={syncError}
              onRefresh={() => {
                void syncAll(token);
              }}
              onPause={handlePause}
              onResume={handleResume}
              onResolveProposal={handleResolveProposal}
            />
          )}
        </main>
      </AppErrorBoundary>
    </Yogurt>
  );
}
