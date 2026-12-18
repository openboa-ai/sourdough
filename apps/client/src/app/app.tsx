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
  cancelWorkItem,
  createFounderWork,
  fetchAgentList,
  fetchBriefing,
  fetchWorkList,
  pauseCompany,
  resolveProposal,
  resumeCompany,
  steerWorkItem,
  streamControlPlaneEvents,
} from "../api/client";
import type {
  AgentSummaryItem,
  BriefingSnapshot,
  ControlPlaneEvent,
  CreateWorkInput,
  ResolveProposalInput,
  WorkSummary,
} from "../api/types";
import { ConnectPanel } from "../features/auth/connect-panel";
import { BriefingScreen } from "../features/briefing/briefing-screen";
import { AppErrorBoundary } from "../shared/error-boundary";

const MAX_EVENTS = 30;
const MAX_SSE_RETRIES = 5;
const SSE_STABLE_MS = 10_000;
const RECONCILE_POLL_MS = 15_000;

function isAuthError(error: unknown): boolean {
  return error instanceof ControlPlaneError && (error.status === 401 || error.status === 403);
}

function errorMessageOf(error: unknown, fallback: string): string {
  return error instanceof Error && error.message.trim().length > 0 ? error.message : fallback;
}

function eventDedupKey(ev: ControlPlaneEvent): string {
  return `${ev.event_id}|${ev.event_type}|${ev.occurred_at}|${ev.summary}`;
}

function prependEvent(
  prev: readonly ControlPlaneEvent[],
  next: ControlPlaneEvent,
): readonly ControlPlaneEvent[] {
  const key = eventDedupKey(next);
  if (prev.some((item) => eventDedupKey(item) === key)) {
    return prev;
  }
  return [next, ...prev].slice(0, MAX_EVENTS);
}

/** Root Sourdough Founder Briefing application scoped inside `@openboa/yogurt`. */
export function App() {
  const [appearance, setAppearance] = useState<Appearance>("auto");
  const [token, setToken] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [briefing, setBriefing] = useState<BriefingSnapshot | null>(null);
  const [workItems, setWorkItems] = useState<readonly WorkSummary[]>([]);
  const [workTruncated, setWorkTruncated] = useState(false);
  const [agents, setAgents] = useState<readonly AgentSummaryItem[]>([]);
  const [events, setEvents] = useState<readonly ControlPlaneEvent[]>([]);
  const [streamState, setStreamState] = useState<"live" | "connecting" | "degraded">("connecting");
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);

  const tokenRef = useRef<string | null>(null);
  const activeControllerRef = useRef<AbortController | null>(null);
  const syncInFlightRef = useRef(false);
  const queuedSyncRef = useRef(false);
  const sseControllerRef = useRef<AbortController | null>(null);
  const sseRetryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const sseRefreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastEventIdRef = useRef<string | null>(null);
  const sessionSeqRef = useRef(0);
  const readSeqRef = useRef(0);
  const sseSeqRef = useRef(0);

  const stopEventStream = useCallback((): void => {
    sseSeqRef.current += 1;
    sseControllerRef.current?.abort();
    sseControllerRef.current = null;
    if (sseRetryTimerRef.current !== null) {
      clearTimeout(sseRetryTimerRef.current);
      sseRetryTimerRef.current = null;
    }
    if (sseRefreshTimerRef.current !== null) {
      clearTimeout(sseRefreshTimerRef.current);
      sseRefreshTimerRef.current = null;
    }
  }, []);

  const abortActiveRead = useCallback((): void => {
    readSeqRef.current += 1;
    syncInFlightRef.current = false;
    queuedSyncRef.current = false;
    activeControllerRef.current?.abort();
    activeControllerRef.current = null;
    setLoading(false);
  }, []);

  const clearAuthSession = useCallback((): void => {
    sessionSeqRef.current += 1;
    stopEventStream();
    abortActiveRead();
    tokenRef.current = null;
    lastEventIdRef.current = null;
    setToken(null);
    setBriefing(null);
    setWorkItems([]);
    setWorkTruncated(false);
    setAgents([]);
    setEvents([]);
    setLastSyncedAt(null);
    setStreamState("connecting");
  }, [abortActiveRead, stopEventStream]);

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

  const syncAllRef = useRef<(activeToken: string) => Promise<void>>(async () => undefined);

  const requestCoalescedSync = useCallback((activeToken: string): void => {
    if (tokenRef.current !== activeToken) {
      return;
    }
    if (syncInFlightRef.current) {
      queuedSyncRef.current = true;
      return;
    }
    void syncAllRef.current(activeToken);
  }, []);

  const startEventStream = useCallback(
    (activeToken: string, attempt = 0): void => {
      if (tokenRef.current !== activeToken) {
        return;
      }
      stopEventStream();
      const sessionSeq = sessionSeqRef.current;
      const sseSeq = sseSeqRef.current;
      const controller = new AbortController();
      sseControllerRef.current = controller;
      setStreamState("connecting");

      const isStreamLive = (): boolean =>
        !controller.signal.aborted &&
        sseSeq === sseSeqRef.current &&
        sessionSeq === sessionSeqRef.current &&
        tokenRef.current === activeToken;

      const scheduleRefresh = (): void => {
        if (sseRefreshTimerRef.current !== null || !isStreamLive()) {
          return;
        }
        sseRefreshTimerRef.current = setTimeout(() => {
          sseRefreshTimerRef.current = null;
          if (isStreamLive()) {
            requestCoalescedSync(activeToken);
          }
        }, 250);
      };

      let openedAt: number | null = null;

      const handleStreamEvent = (ev: ControlPlaneEvent): void => {
        if (!isStreamLive()) {
          return;
        }
        if (ev.cursor_id !== null) {
          lastEventIdRef.current = ev.cursor_id;
        }
        setEvents((prev) => prependEvent(prev, ev));
        scheduleRefresh();
      };

      const scheduleReconnect = (): void => {
        setStreamState("degraded");
        const stable = openedAt !== null && Date.now() - openedAt >= SSE_STABLE_MS;
        const nextAttempt = stable ? 0 : attempt;
        if (nextAttempt >= MAX_SSE_RETRIES) {
          sseControllerRef.current = null;
          return;
        }
        const delayMs = Math.min(10_000, 1_000 * 2 ** nextAttempt);
        const retryAttempt = nextAttempt + 1;
        sseRetryTimerRef.current = setTimeout(() => {
          sseRetryTimerRef.current = null;
          startEventStream(activeToken, retryAttempt);
        }, delayMs);
      };

      void (async () => {
        try {
          await streamControlPlaneEvents({
            token: activeToken,
            lastEventId: lastEventIdRef.current,
            signal: controller.signal,
            onOpen: () => {
              if (isStreamLive()) {
                openedAt = Date.now();
                setStreamState("live");
              }
            },
            onEvent: handleStreamEvent,
          });
        } catch (err: unknown) {
          if (!isStreamLive()) {
            return;
          }
          if (isAuthError(err)) {
            reportError(err, "Authentication required.");
            return;
          }
        }
        if (isStreamLive()) {
          scheduleReconnect();
        }
      })();
    },
    [reportError, requestCoalescedSync, stopEventStream],
  );

  const syncAll = useCallback(
    async (activeToken: string): Promise<void> => {
      if (tokenRef.current !== activeToken) {
        return;
      }
      activeControllerRef.current?.abort();
      const controller = new AbortController();
      activeControllerRef.current = controller;
      syncInFlightRef.current = true;
      const sessionSeq = sessionSeqRef.current;
      const readSeq = ++readSeqRef.current;
      const isCurrent = (): boolean =>
        !controller.signal.aborted &&
        readSeq === readSeqRef.current &&
        sessionSeq === sessionSeqRef.current &&
        tokenRef.current === activeToken;

      const finishRead = (): void => {
        syncInFlightRef.current = false;
        setLoading(false);
        if (queuedSyncRef.current) {
          queuedSyncRef.current = false;
          void syncAllRef.current(activeToken);
        }
      };

      setLoading(true);
      try {
        const [nextBriefing, nextWork, nextAgents] = await Promise.all([
          fetchBriefing(activeToken, controller.signal),
          fetchWorkList(activeToken, controller.signal),
          fetchAgentList(activeToken, controller.signal),
        ]);
        if (!isCurrent()) {
          return;
        }
        setBriefing(nextBriefing);
        setWorkItems(nextWork.items);
        setWorkTruncated(nextWork.truncated);
        setAgents(nextAgents);
        setLastSyncedAt(new Date().toISOString());
        setSyncError(null);
        if (sseControllerRef.current === null) {
          startEventStream(activeToken);
        }
      } catch (err: unknown) {
        if (isCurrent()) {
          reportError(err, "Control Plane unreachable.");
        }
      } finally {
        if (isCurrent()) {
          finishRead();
        }
      }
    },
    [reportError, startEventStream],
  );

  syncAllRef.current = syncAll;

  useEffect(() => {
    if (token === null) {
      return;
    }
    const timer = setInterval(() => {
      requestCoalescedSync(token);
    }, RECONCILE_POLL_MS);
    return () => {
      clearInterval(timer);
    };
  }, [token, requestCoalescedSync]);

  useEffect(() => {
    return () => {
      sessionSeqRef.current += 1;
      readSeqRef.current += 1;
      stopEventStream();
      activeControllerRef.current?.abort();
      activeControllerRef.current = null;
    };
  }, [stopEventStream]);

  function handleConnect(nextToken: string): void {
    sessionSeqRef.current += 1;
    stopEventStream();
    lastEventIdRef.current = null;
    tokenRef.current = nextToken;
    setToken(nextToken);
    setEvents([]);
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
      if (sessionSeq === sessionSeqRef.current && tokenRef.current === activeToken) {
        await syncAll(activeToken);
      }
    } catch (err: unknown) {
      if (sessionSeq === sessionSeqRef.current && tokenRef.current === activeToken) {
        abortActiveRead();
        reportError(err, fallbackMessage);
      }
    }
  }

  async function runInlineMutation<T>(action: (activeToken: string) => Promise<T>): Promise<T> {
    const activeToken = tokenRef.current;
    if (activeToken === null) {
      throw new Error("Not connected to Control Plane.");
    }
    const sessionSeq = sessionSeqRef.current;
    const isSameSession = (): boolean =>
      sessionSeq === sessionSeqRef.current && tokenRef.current === activeToken;
    abortActiveRead();
    try {
      const result = await action(activeToken);
      if (isSameSession()) {
        await syncAll(activeToken);
      }
      return result;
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
              workItems={workItems}
              workTruncated={workTruncated}
              agents={agents}
              events={events}
              lastSyncedAt={lastSyncedAt}
              streamState={streamState}
              syncError={syncError}
              onRefresh={() => {
                void syncAll(token);
              }}
              onReconnectStream={() => {
                startEventStream(token);
                void syncAll(token);
              }}
              onPause={(reason) =>
                runCompanyMutation((t) => pauseCompany(t, reason), "Failed to pause company.")
              }
              onResume={() =>
                runCompanyMutation((t) => resumeCompany(t), "Failed to resume company.")
              }
              onResolveProposal={(proposalId: string, input: ResolveProposalInput) =>
                runInlineMutation((t) => resolveProposal(t, proposalId, input))
              }
              onCreateWork={(input: CreateWorkInput) =>
                runInlineMutation((t) => createFounderWork(t, input))
              }
              onSteerWork={(workId: string, note: string) =>
                runInlineMutation((t) => steerWorkItem(t, workId, note))
              }
              onCancelWork={(workId: string, reason: string) =>
                runInlineMutation((t) => cancelWorkItem(t, workId, reason))
              }
            />
          )}
        </main>
      </AppErrorBoundary>
    </Yogurt>
  );
}
