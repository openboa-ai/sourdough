import {
  createContext,
  type ReactNode,
  type RefObject,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { AdminApiError, SourdoughAdminClient } from "../api/client";
import {
  detectDefaultBaseUrl,
  loadSavedCompanies,
  saveBaseUrl,
  upsertSavedCompany,
} from "../api/connection";
import { readDesktopToken, saveDesktopToken, subscribeDesktopEvents } from "../api/desktopBridge";
import { type SseConnectionState, subscribeAdminEvents } from "../api/sse";
import type { SavedCompanyEntry, SsePulseEvent } from "../api/types";
import { type SnapshotSyncCallbacks, useCompanySnapshot } from "./snapshotStore";
import { useUiState } from "./uiStateStore";

interface ConnectionContextValue {
  baseUrl: string;
  token: string;
  savedCompanies: SavedCompanyEntry[];
  connected: boolean;
  connecting: boolean;
  connectionError: string | null;
  sseState: SseConnectionState;
  ssePermanentError: string | null;
  client: SourdoughAdminClient | null;
  connect: (url: string, bearerToken: string) => Promise<boolean>;
  switchCompany: (url: string) => Promise<void>;
  disconnect: () => void;
  refreshAll: () => Promise<void>;
}

const ConnectionContext = createContext<ConnectionContextValue | null>(null);

function formatConnectError(err: unknown): string {
  if (err instanceof AdminApiError && err.status === 401) {
    return "Sign-in token required (HTTP 401). Enter your instance access token.";
  }
  return err instanceof Error ? err.message : "Could not reach the Sourdough server.";
}

function handleMaybeUnauthorized(err: unknown, onUnauthorized: () => void): void {
  if (err instanceof AdminApiError && err.status === 401) {
    onUnauthorized();
  }
}

interface SseStreamBridgeOptions {
  baseUrl: string;
  token: string;
  client: SourdoughAdminClient;
  syncCallbacks: SnapshotSyncCallbacks;
  prevSseStateRef: RefObject<SseConnectionState>;
  pendingTopicsRef: RefObject<Set<string>>;
  debounceTimerRef: RefObject<number | null>;
  setSseState: (state: SseConnectionState) => void;
  setSsePermanentError: (message: string | null) => void;
  fetchSnapshot: (api: SourdoughAdminClient, callbacks: SnapshotSyncCallbacks) => Promise<void>;
  refreshTopics: (
    api: SourdoughAdminClient,
    topics: Set<string>,
    callbacks: SnapshotSyncCallbacks,
  ) => Promise<void>;
  appendPulseEvent: (ev: SsePulseEvent) => void;
  handleUnauthorized: () => void;
}

function startSseBridge(opts: SseStreamBridgeOptions): () => void {
  const stop = subscribeAdminEvents({
    baseUrl: opts.baseUrl,
    token: opts.token,
    onUnauthorized: opts.handleUnauthorized,
    onPermanentError: (status) => {
      opts.setSsePermanentError(
        `Live event stream unavailable (HTTP ${status}). Manual refresh remains available.`,
      );
    },
    onStateChange: (nextState) => {
      const prev = opts.prevSseStateRef.current;
      opts.prevSseStateRef.current = nextState;
      opts.setSseState(nextState);
      if (nextState === "live") {
        opts.setSsePermanentError(null);
      }
      if (prev === "reconnecting" && nextState === "live") {
        void opts
          .fetchSnapshot(opts.client, opts.syncCallbacks)
          .catch((err) => handleMaybeUnauthorized(err, opts.handleUnauthorized));
      }
    },
    onEvent: (ev) => {
      opts.appendPulseEvent(ev);
      // Ephemeral high-frequency shift.progress updates live Desk traces in place
      // without triggering full-domain HTTP refetch storms.
      if (ev.event_type === "shift.progress") {
        return;
      }
      opts.pendingTopicsRef.current.add(ev.event_type);
      if (opts.debounceTimerRef.current !== null) {
        window.clearTimeout(opts.debounceTimerRef.current);
      }
      opts.debounceTimerRef.current = window.setTimeout(() => {
        const topics = new Set(opts.pendingTopicsRef.current);
        opts.pendingTopicsRef.current.clear();
        void opts
          .refreshTopics(opts.client, topics, opts.syncCallbacks)
          .catch((err) => handleMaybeUnauthorized(err, opts.handleUnauthorized));
      }, 220);
    },
  });

  return () => {
    stop();
    if (opts.debounceTimerRef.current !== null) {
      window.clearTimeout(opts.debounceTimerRef.current);
      opts.debounceTimerRef.current = null;
    }
    opts.pendingTopicsRef.current.clear();
  };
}

export function ConnectionProvider({ children }: { children: ReactNode }) {
  const { pushToast, resetTransientUi } = useUiState();
  const {
    activeInstanceIdRef,
    fetchSnapshot,
    refreshTopics,
    appendPulseEvent,
    resetSnapshot,
    invalidatePendingFetches,
  } = useCompanySnapshot();

  const [baseUrl, setBaseUrl] = useState<string>(() => detectDefaultBaseUrl());
  const [token, setToken] = useState<string>("");
  const [savedCompanies, setSavedCompanies] = useState<SavedCompanyEntry[]>(() =>
    loadSavedCompanies(),
  );
  const [connected, setConnected] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const [sseState, setSseState] = useState<SseConnectionState>("disconnected");
  const [ssePermanentError, setSsePermanentError] = useState<string | null>(null);

  const prevSseStateRef = useRef<SseConnectionState>("disconnected");
  const pendingTopicsRef = useRef<Set<string>>(new Set());
  const debounceTimerRef = useRef<number | null>(null);

  const client = useMemo(
    () => (connected ? new SourdoughAdminClient(baseUrl, token) : null),
    [connected, baseUrl, token],
  );

  const syncCallbacks = useMemo<SnapshotSyncCallbacks>(
    () => ({
      onInstanceChanged: () => resetTransientUi(false),
      onCompanyMetadata: (url, companyName, instanceId) => {
        setSavedCompanies(upsertSavedCompany(url, companyName, instanceId));
      },
    }),
    [resetTransientUi],
  );

  const resetInstanceState = useCallback(
    (resetWorkspace = false) => {
      resetSnapshot();
      resetTransientUi(resetWorkspace);
    },
    [resetSnapshot, resetTransientUi],
  );

  const handleUnauthorized = useCallback(() => {
    invalidatePendingFetches();
    setConnected(false);
    setToken("");
    setSseState("disconnected");
    setSsePermanentError(null);
    resetInstanceState(false);
    setConnectionError("Session access ended (HTTP 401). Sign in again to continue.");
  }, [invalidatePendingFetches, resetInstanceState]);

  const refreshAll = useCallback(async () => {
    if (!client) return;
    try {
      await fetchSnapshot(client, syncCallbacks);
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 401) {
        handleUnauthorized();
      } else {
        pushToast(err instanceof Error ? err.message : "Could not refresh company state.");
      }
    }
  }, [client, fetchSnapshot, syncCallbacks, handleUnauthorized, pushToast]);

  const connect = useCallback(
    async (url: string, bearerToken: string): Promise<boolean> => {
      setConnecting(true);
      setConnectionError(null);
      setSsePermanentError(null);
      try {
        const probe = new SourdoughAdminClient(url, bearerToken);
        await probe.health();
        const st = await probe.status();
        if (activeInstanceIdRef.current && activeInstanceIdRef.current !== st.instance_id) {
          resetInstanceState(false);
        }
        if (bearerToken) {
          void saveDesktopToken(st.instance_id, bearerToken);
        }
        saveBaseUrl(url);
        setBaseUrl(url);
        setToken(bearerToken);
        setConnected(true);
        await fetchSnapshot(probe, syncCallbacks);
        return true;
      } catch (err) {
        setConnectionError(formatConnectError(err));
        return false;
      } finally {
        setConnecting(false);
      }
    },
    [activeInstanceIdRef, fetchSnapshot, resetInstanceState, syncCallbacks],
  );

  const switchCompany = useCallback(
    async (url: string) => {
      if (url === baseUrl && connected) return;
      invalidatePendingFetches();
      resetInstanceState(false);
      const saved = savedCompanies.find((entry) => entry.baseUrl === url);
      const cachedToken = saved?.instanceId
        ? ((await readDesktopToken(saved.instanceId)) ?? "")
        : "";
      const ok = await connect(url, cachedToken);
      if (!ok) {
        setBaseUrl(url);
        setConnected(false);
        setToken("");
      }
    },
    [baseUrl, connected, connect, invalidatePendingFetches, resetInstanceState, savedCompanies],
  );

  const disconnect = useCallback(() => {
    invalidatePendingFetches();
    activeInstanceIdRef.current = null;
    setConnected(false);
    setToken("");
    setSseState("disconnected");
    setSsePermanentError(null);
    resetInstanceState(true);
    setConnectionError(null);
  }, [activeInstanceIdRef, invalidatePendingFetches, resetInstanceState]);

  const autoAttempted = useRef(false);
  useEffect(() => {
    if (autoAttempted.current) return;
    autoAttempted.current = true;
    void (async () => {
      const saved = loadSavedCompanies().find((entry) => entry.baseUrl === baseUrl);
      const storedToken = saved?.instanceId
        ? ((await readDesktopToken(saved.instanceId)) ?? "")
        : "";
      const probe = new SourdoughAdminClient(baseUrl, storedToken);
      try {
        await probe.health();
        await probe.status();
        if (storedToken) setToken(storedToken);
        setConnected(true);
        await fetchSnapshot(probe, syncCallbacks);
      } catch {
        // Stay on ConnectionScreen so the operator can choose target or enter token.
      }
    })();
  }, [baseUrl, fetchSnapshot, syncCallbacks]);

  // External event bridges: Native Desktop tray commands + topic-scoped SSE stream
  useEffect(() => {
    const unsubDesktop = subscribeDesktopEvents({
      onSync: () => {
        if (client && connected) {
          void fetchSnapshot(client, syncCallbacks).catch(() => undefined);
        }
      },
      onSwitchCompany: () => {
        disconnect();
      },
    });
    const unsubSse =
      connected && client
        ? startSseBridge({
            baseUrl,
            token,
            client,
            syncCallbacks,
            prevSseStateRef,
            pendingTopicsRef,
            debounceTimerRef,
            setSseState,
            setSsePermanentError,
            fetchSnapshot,
            refreshTopics,
            appendPulseEvent,
            handleUnauthorized,
          })
        : undefined;
    return () => {
      unsubDesktop();
      unsubSse?.();
    };
  }, [
    connected,
    client,
    baseUrl,
    token,
    fetchSnapshot,
    refreshTopics,
    syncCallbacks,
    appendPulseEvent,
    handleUnauthorized,
    disconnect,
  ]);

  const value = useMemo<ConnectionContextValue>(
    () => ({
      baseUrl,
      token,
      savedCompanies,
      connected,
      connecting,
      connectionError,
      sseState,
      ssePermanentError,
      client,
      connect,
      switchCompany,
      disconnect,
      refreshAll,
    }),
    [
      baseUrl,
      token,
      savedCompanies,
      connected,
      connecting,
      connectionError,
      sseState,
      ssePermanentError,
      client,
      connect,
      switchCompany,
      disconnect,
      refreshAll,
    ],
  );

  return <ConnectionContext.Provider value={value}>{children}</ConnectionContext.Provider>;
}

export function useConnection(): ConnectionContextValue {
  const ctx = useContext(ConnectionContext);
  if (!ctx) throw new Error("useConnection must be used inside ConnectionProvider.");
  return ctx;
}
