import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { AdminApiError, SourdoughAdminClient } from "../api/client";
import {
  detectDefaultBaseUrl,
  loadAppearance,
  saveAppearance,
  saveBaseUrl,
} from "../api/connection";
import { subscribeAdminEvents, type SseConnectionState } from "../api/sse";
import type {
  AdminStatus,
  AgentItem,
  AppearanceMode,
  AuditEntryItem,
  ChannelItem,
  ConfigSnapshot,
  ConnectorCatalogEntry,
  ConnectorItem,
  IncomeStatementReport,
  LedgerAccountItem,
  LedgerTxItem,
  OutboxItem,
  PolicyItem,
  ShiftItem,
  SsePulseEvent,
  TimerItem,
  TrialBalanceReport,
  UsageRecordItem,
  WorkItem,
  WorkspaceId,
} from "../api/types";

export interface ToastNotice {
  id: string;
  message: string;
}

export interface CompanyDataState {
  status: AdminStatus | null;
  agents: AgentItem[];
  channels: ChannelItem[];
  workItems: WorkItem[];
  shifts: ShiftItem[];
  policies: PolicyItem[];
  timers: TimerItem[];
  accounts: LedgerAccountItem[];
  transactions: LedgerTxItem[];
  trialBalance: TrialBalanceReport | null;
  incomeStatement: IncomeStatementReport | null;
  usageSummary: {
    total_records: number;
    total_input_tokens: number;
    total_output_tokens: number;
    total_api_cost_minor: number;
  } | null;
  usageRecords: UsageRecordItem[];
  connectors: ConnectorItem[];
  catalog: ConnectorCatalogEntry[];
  outbox: OutboxItem[];
  auditEntries: AuditEntryItem[];
  configSnapshot: ConfigSnapshot | null;
  pulseEvents: SsePulseEvent[];
}

const EMPTY_DATA: CompanyDataState = {
  status: null,
  agents: [],
  channels: [],
  workItems: [],
  shifts: [],
  policies: [],
  timers: [],
  accounts: [],
  transactions: [],
  trialBalance: null,
  incomeStatement: null,
  usageSummary: null,
  usageRecords: [],
  connectors: [],
  catalog: [],
  outbox: [],
  auditEntries: [],
  configSnapshot: null,
  pulseEvents: [],
};

interface CompanyContextValue {
  baseUrl: string;
  token: string;
  connected: boolean;
  connecting: boolean;
  connectionError: string | null;
  sseState: SseConnectionState;
  appearance: AppearanceMode;
  workspace: WorkspaceId;
  client: SourdoughAdminClient | null;
  data: CompanyDataState;
  loadingData: boolean;
  toasts: ToastNotice[];
  setWorkspace: (ws: WorkspaceId) => void;
  toggleAppearance: () => void;
  connect: (url: string, bearerToken: string) => Promise<boolean>;
  disconnect: () => void;
  refreshAll: () => Promise<void>;
  pushToast: (message: string) => void;
  dismissToast: (id: string) => void;
}

const CompanyContext = createContext<CompanyContextValue | null>(null);

export function CompanyProvider({ children }: { children: ReactNode }) {
  const [baseUrl, setBaseUrl] = useState<string>(() => detectDefaultBaseUrl());
  const [token, setToken] = useState<string>("");
  const [connected, setConnected] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const [sseState, setSseState] = useState<SseConnectionState>("disconnected");
  const [appearance, setAppearance] = useState<AppearanceMode>(() => loadAppearance());
  const [workspace, setWorkspace] = useState<WorkspaceId>("overview");
  const [data, setData] = useState<CompanyDataState>(EMPTY_DATA);
  const [loadingData, setLoadingData] = useState(false);
  const [toasts, setToasts] = useState<ToastNotice[]>([]);

  const client = useMemo(
    () => (connected ? new SourdoughAdminClient(baseUrl, token) : null),
    [connected, baseUrl, token],
  );

  const pushToast = useCallback((message: string) => {
    const id = `toast-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    setToasts((prev) => [...prev.slice(-3), { id, message }]);
    window.setTimeout(() => {
      setToasts((prev) => prev.filter((item) => item.id !== id));
    }, 4500);
  }, []);

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const toggleAppearance = useCallback(() => {
    setAppearance((prev) => {
      const next: AppearanceMode = prev === "light" ? "dark" : "light";
      saveAppearance(next);
      return next;
    });
  }, []);

  const fetchSnapshot = useCallback(async (api: SourdoughAdminClient) => {
    setLoadingData(true);
    try {
      const status = await api.status();
      if (status.agent_count === 0) {
        const configSnapshot = await api.getConfig().catch(() => null);
        setData((prev) => ({
          ...EMPTY_DATA,
          status,
          configSnapshot,
          pulseEvents: prev.pulseEvents,
        }));
        return;
      }

      const [
        agentsRes,
        channelsRes,
        workRes,
        shiftsRes,
        policiesRes,
        timersRes,
        accountsRes,
        txRes,
        tbRes,
        isRes,
        usageSumRes,
        usageRawRes,
        connRes,
        catRes,
        outboxRes,
        auditRes,
        configRes,
      ] = await Promise.all([
        api.callAction<{ agents: AgentItem[] }>("agent.list", { limit: 100 }),
        api.callAction<{ channels: ChannelItem[] }>("collab.list_channels", { limit: 100 }),
        api.callAction<{ items: WorkItem[] }>("work.list", { concise: false, limit: 100 }),
        api.listShifts(undefined, 40).catch(() => ({ shifts: [] })),
        api.callAction<{ policies: PolicyItem[] }>("policy.list", { limit: 100 }).catch(() => ({
          policies: [],
        })),
        api.callAction<{ timers: TimerItem[] }>("timer.list", { limit: 100 }).catch(() => ({
          timers: [],
        })),
        api.callAction<{ accounts: LedgerAccountItem[] }>("ledger.accounts", { mode: "list" }).catch(
          () => ({ accounts: [] }),
        ),
        api.callAction<{ transactions: LedgerTxItem[] }>("ledger.transactions", { limit: 100 }).catch(
          () => ({ transactions: [] }),
        ),
        api.callAction<TrialBalanceReport>("ledger.report", { kind: "trial_balance" }).catch(
          () => null,
        ),
        api.callAction<IncomeStatementReport>("ledger.report", { kind: "income_statement" }).catch(
          () => null,
        ),
        api
          .callAction<{
            total_records: number;
            total_input_tokens: number;
            total_output_tokens: number;
            total_api_cost_minor: number;
          }>("usage.report", { mode: "summary" })
          .catch(() => null),
        api.callAction<{ records: UsageRecordItem[] }>("usage.report", { mode: "raw", limit: 100 }).catch(
          () => ({ records: [] }),
        ),
        api.listConnectors().catch(() => ({ connectors: [] })),
        api.listConnectorCatalog().catch(() => ({ adapters: [] })),
        api.callAction<{ outbox: OutboxItem[] }>("outbox.list", { limit: 100 }).catch(() => ({
          outbox: [],
        })),
        api.callAction<{ entries: AuditEntryItem[] }>("audit.list", { limit: 100 }).catch(() => ({
          entries: [],
        })),
        api.getConfig().catch(() => null),
      ]);

      setData((prev) => ({
        status,
        agents: agentsRes.agents ?? [],
        channels: channelsRes.channels ?? [],
        workItems: workRes.items ?? [],
        shifts: shiftsRes.shifts ?? [],
        policies: policiesRes.policies ?? [],
        timers: timersRes.timers ?? [],
        accounts: accountsRes.accounts ?? [],
        transactions: txRes.transactions ?? [],
        trialBalance: tbRes,
        incomeStatement: isRes,
        usageSummary: usageSumRes,
        usageRecords: usageRawRes.records ?? [],
        connectors: connRes.connectors ?? [],
        catalog: catRes.adapters ?? [],
        outbox: outboxRes.outbox ?? [],
        auditEntries: auditRes.entries ?? [],
        configSnapshot: configRes,
        pulseEvents: prev.pulseEvents,
      }));
    } finally {
      setLoadingData(false);
    }
  }, []);

  const refreshAll = useCallback(async () => {
    if (!client) return;
    try {
      await fetchSnapshot(client);
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 401) {
        setConnected(false);
        setConnectionError("Admin bearer token rejected (HTTP 401). Re-enter credentials.");
      } else {
        pushToast(err instanceof Error ? err.message : "Failed to refresh Control Plane state.");
      }
    }
  }, [client, fetchSnapshot, pushToast]);

  const connect = useCallback(
    async (url: string, bearerToken: string): Promise<boolean> => {
      setConnecting(true);
      setConnectionError(null);
      try {
        const probe = new SourdoughAdminClient(url, bearerToken);
        await probe.health();
        await probe.status();
        saveBaseUrl(url);
        setBaseUrl(url);
        setToken(bearerToken);
        setConnected(true);
        await fetchSnapshot(probe);
        return true;
      } catch (err) {
        if (err instanceof AdminApiError && err.status === 401) {
          setConnectionError(
            "Authentication required (HTTP 401). Enter the configured SOURDOUGH_ADMIN_TOKEN.",
          );
        } else {
          setConnectionError(
            err instanceof Error ? err.message : "Could not reach Sourdough Control Plane.",
          );
        }
        return false;
      } finally {
        setConnecting(false);
      }
    },
    [fetchSnapshot],
  );

  const disconnect = useCallback(() => {
    setConnected(false);
    setToken("");
    setSseState("disconnected");
    setData(EMPTY_DATA);
    setConnectionError(null);
  }, []);

  // Auto-attach silently on first load if default loopback/origin server requires no token.
  const autoAttempted = useRef(false);
  useEffect(() => {
    if (autoAttempted.current) return;
    autoAttempted.current = true;
    void (async () => {
      const probe = new SourdoughAdminClient(baseUrl, "");
      try {
        await probe.health();
        await probe.status();
        setConnected(true);
        await fetchSnapshot(probe);
      } catch {
        // Stay on ConnectionScreen so the operator can pick target or supply bearer token.
      }
    })();
  }, [baseUrl, fetchSnapshot]);

  // Live SSE stream via streaming fetch() carrying Authorization: Bearer (never URL query tokens).
  const debounceTimer = useRef<number | null>(null);
  useEffect(() => {
    if (!connected || !client) return;
    const stop = subscribeAdminEvents({
      baseUrl,
      token,
      onStateChange: setSseState,
      onEvent: (ev) => {
        setData((prev) => ({
          ...prev,
          pulseEvents: [ev, ...prev.pulseEvents.filter((p) => p.event_id !== ev.event_id)].slice(
            0,
            60,
          ),
        }));
        if (debounceTimer.current !== null) {
          window.clearTimeout(debounceTimer.current);
        }
        debounceTimer.current = window.setTimeout(() => {
          void fetchSnapshot(client).catch(() => undefined);
        }, 350);
      },
    });
    return () => {
      stop();
      if (debounceTimer.current !== null) {
        window.clearTimeout(debounceTimer.current);
        debounceTimer.current = null;
      }
    };
  }, [connected, client, baseUrl, token, fetchSnapshot]);

  const value = useMemo<CompanyContextValue>(
    () => ({
      baseUrl,
      token,
      connected,
      connecting,
      connectionError,
      sseState,
      appearance,
      workspace,
      client,
      data,
      loadingData,
      toasts,
      setWorkspace,
      toggleAppearance,
      connect,
      disconnect,
      refreshAll,
      pushToast,
      dismissToast,
    }),
    [
      baseUrl,
      token,
      connected,
      connecting,
      connectionError,
      sseState,
      appearance,
      workspace,
      client,
      data,
      loadingData,
      toasts,
      toggleAppearance,
      connect,
      disconnect,
      refreshAll,
      pushToast,
      dismissToast,
    ],
  );

  return <CompanyContext.Provider value={value}>{children}</CompanyContext.Provider>;
}

export function useCompany(): CompanyContextValue {
  const ctx = useContext(CompanyContext);
  if (!ctx) throw new Error("useCompany must be used inside CompanyProvider.");
  return ctx;
}
