import {
  createContext,
  type ReactNode,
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
import type { SavedCompanyEntry } from "../api/types";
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
        if (err instanceof AdminApiError && err.status === 401) {
          setConnectionError(
            "Sign-in token required (HTTP 401). Enter your instance access token.",
          );
        } else {
          setConnectionError(
            err instanceof Error ? err.message : "Could not reach the Sourdough server.",
          );
        }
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

  // Listen for Native Desktop tray commands (Sync now / Switch company)
  useEffect(() => {
    return subscribeDesktopEvents({
      onSync: () => {
        if (client && connected) {
          void fetchSnapshot(client, syncCallbacks).catch(() => undefined);
        }
      },
      onSwitchCompany: () => {
        disconnect();
      },
    });
  }, [client, connected, fetchSnapshot, syncCallbacks, disconnect]);

  // Topic-scoped SSE stream + mandatory resync on reconnecting -> live or sse.replay_gap
  useEffect(() => {
    if (!connected || !client) return;
    const stop = subscribeAdminEvents({
      baseUrl,
      token,
      onUnauthorized: handleUnauthorized,
      onPermanentError: (status) => {
        setSsePermanentError(
          `Live event stream unavailable (HTTP ${status}). Manual refresh remains available.`,
        );
      },
      onStateChange: (nextState) => {
        const prev = prevSseStateRef.current;
        prevSseStateRef.current = nextState;
        setSseState(nextState);
        if (nextState === "live") {
          setSsePermanentError(null);
        }
        if (prev === "reconnecting" && nextState === "live") {
          void fetchSnapshot(client, syncCallbacks).catch((err) => {
            if (err instanceof AdminApiError && err.status === 401) {
              handleUnauthorized();
            }
          });
        }
      },
      onEvent: (ev) => {
        appendPulseEvent(ev);
        // Ephemeral high-frequency shift.progress updates live Desk traces in place
        // without triggering full-domain HTTP refetch storms.
        if (ev.event_type === "shift.progress") {
          return;
        }
        pendingTopicsRef.current.add(ev.event_type);
        if (debounceTimerRef.current !== null) {
          window.clearTimeout(debounceTimerRef.current);
        }
        debounceTimerRef.current = window.setTimeout(() => {
          const topics = new Set(pendingTopicsRef.current);
          pendingTopicsRef.current.clear();
          void refreshTopics(client, topics, syncCallbacks).catch((err) => {
            if (err instanceof AdminApiError && err.status === 401) {
              handleUnauthorized();
            }
          });
        }, 220);
      },
    });
    return () => {
      stop();
      if (debounceTimerRef.current !== null) {
        window.clearTimeout(debounceTimerRef.current);
        debounceTimerRef.current = null;
      }
      pendingTopicsRef.current.clear();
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
