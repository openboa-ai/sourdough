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
  ActiveAppView,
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
  MessageItem,
  OutboxItem,
  PolicyItem,
  RepoCommitItem,
  RepoFileEntry,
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

export interface DirectCeoPrefill {
  contextLabel?: string;
  initialText?: string;
  urgent?: boolean;
}

export interface CompanyDataState {
  status: AdminStatus | null;
  agents: AgentItem[];
  channels: ChannelItem[];
  channelMessages: Record<string, MessageItem[]>;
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
  repoFiles: RepoFileEntry[];
  repoCommits: RepoCommitItem[];
  pulseEvents: SsePulseEvent[];
}

const EMPTY_DATA: CompanyDataState = {
  status: null,
  agents: [],
  channels: [],
  channelMessages: {},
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
  repoFiles: [],
  repoCommits: [],
  pulseEvents: [],
};

const LAST_VISIT_KEY = "sourdough.link.lastVisitMs";

function readLastVisit(): number | null {
  if (typeof window === "undefined") return null;
  const raw = window.localStorage.getItem(LAST_VISIT_KEY);
  const parsed = raw ? Number(raw) : NaN;
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

export async function approveWorkProposal(
  client: SourdoughAdminClient,
  item: WorkItem,
): Promise<{ publishedBranch: string | null }> {
  let links = item.links;
  if (links === undefined) {
    const full = await client
      .callAction<WorkItem>("work.get", { work_id: item.work_id })
      .catch(() => item);
    links = full.links;
  }
  const branchName = (links ?? []).find((l) => l.startsWith("work/")) ?? null;
  if (branchName) {
    await client.callAction("company.publish", {
      mode: "merge",
      branch: branchName,
      work_id: item.work_id,
      title: `Board merge: ${item.title}`,
    });
  }
  await client.callAction("work.update", {
    work_id: item.work_id,
    expected_version: item.version,
    status: "done",
  });
  return { publishedBranch: branchName };
}

interface CompanyContextValue {
  baseUrl: string;
  token: string;
  connected: boolean;
  connecting: boolean;
  connectionError: string | null;
  sseState: SseConnectionState;
  lastSyncedAt: number | null;
  lastVisitAt: number | null;
  digestDismissed: boolean;
  appearance: AppearanceMode;
  workspace: WorkspaceId;
  activeAppView: ActiveAppView | null;
  client: SourdoughAdminClient | null;
  data: CompanyDataState;
  loadingData: boolean;
  toasts: ToastNotice[];
  directCeoOpen: boolean;
  directCeoPrefill: DirectCeoPrefill | null;
  connectAppOpen: boolean;
  inspectedAgentId: string | null;
  inspectedRepoPath: string | null;
  setWorkspace: (ws: WorkspaceId) => void;
  openAppView: (connectorName: string, viewId: string) => void;
  openDirectCeo: (prefill?: DirectCeoPrefill) => void;
  closeDirectCeo: () => void;
  openConnectApp: () => void;
  closeConnectApp: () => void;
  openEmployeeDesk: (agentId: string) => void;
  closeEmployeeDesk: () => void;
  openRepoFile: (path: string) => void;
  clearInspectedRepoPath: () => void;
  loadChannelMessages: (channelId: string) => Promise<MessageItem[]>;
  dismissDigest: () => void;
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
  const [lastSyncedAt, setLastSyncedAt] = useState<number | null>(null);
  const [lastVisitAt] = useState<number | null>(() => readLastVisit());
  const [digestDismissed, setDigestDismissed] = useState(false);
  const [appearance, setAppearance] = useState<AppearanceMode>(() => loadAppearance());
  const [workspace, setWorkspaceState] = useState<WorkspaceId>("company");
  const [activeAppView, setActiveAppView] = useState<ActiveAppView | null>(null);
  const [data, setData] = useState<CompanyDataState>(EMPTY_DATA);
  const [loadingData, setLoadingData] = useState(false);
  const [toasts, setToasts] = useState<ToastNotice[]>([]);

  // Global slide-over Sheets
  const [directCeoOpen, setDirectCeoOpen] = useState(false);
  const [directCeoPrefill, setDirectCeoPrefill] = useState<DirectCeoPrefill | null>(null);
  const [connectAppOpen, setConnectAppOpen] = useState(false);
  const [inspectedAgentId, setInspectedAgentId] = useState<string | null>(null);
  const [inspectedRepoPath, setInspectedRepoPath] = useState<string | null>(null);
  const loadedChannelIdsRef = useRef<Set<string>>(new Set());
  const snapshotSeqRef = useRef(0);
  const prevSseStateRef = useRef<SseConnectionState>("disconnected");

  const client = useMemo(
    () => (connected ? new SourdoughAdminClient(baseUrl, token) : null),
    [connected, baseUrl, token],
  );

  const setWorkspace = useCallback((ws: WorkspaceId) => {
    setWorkspaceState(ws);
    if (ws !== "app") {
      setActiveAppView(null);
    }
  }, []);

  const openAppView = useCallback((connectorName: string, viewId: string) => {
    setActiveAppView({ connectorName, viewId });
    setWorkspaceState("app");
  }, []);

  const openDirectCeo = useCallback((prefill?: DirectCeoPrefill) => {
    setDirectCeoPrefill(prefill ?? null);
    setDirectCeoOpen(true);
  }, []);

  const closeDirectCeo = useCallback(() => {
    setDirectCeoOpen(false);
    setDirectCeoPrefill(null);
  }, []);

  const openConnectApp = useCallback(() => setConnectAppOpen(true), []);
  const closeConnectApp = useCallback(() => setConnectAppOpen(false), []);
  const openEmployeeDesk = useCallback((agentId: string) => setInspectedAgentId(agentId), []);
  const closeEmployeeDesk = useCallback(() => setInspectedAgentId(null), []);

  const openRepoFile = useCallback((path: string) => {
    setInspectedRepoPath(path);
    setWorkspaceState("repository");
  }, []);

  const clearInspectedRepoPath = useCallback(() => {
    setInspectedRepoPath(null);
  }, []);

  const loadChannelMessages = useCallback(
    async (channelId: string): Promise<MessageItem[]> => {
      if (!client || !channelId) return [];
      loadedChannelIdsRef.current.add(channelId);
      const res = await client
        .callAction<{ messages: MessageItem[] }>("collab.read", {
          channel_id: channelId,
          mode: "history",
          limit: 40,
        })
        .catch(() => ({ messages: [] }));
      const messages = res.messages ?? [];
      setData((prev) => ({
        ...prev,
        channelMessages: {
          ...prev.channelMessages,
          [channelId]: messages,
        },
      }));
      return messages;
    },
    [client],
  );

  const dismissDigest = useCallback(() => {
    setDigestDismissed(true);
    if (typeof window !== "undefined") {
      window.localStorage.setItem(LAST_VISIT_KEY, String(Date.now()));
    }
  }, []);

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
    const seq = ++snapshotSeqRef.current;
    setLoadingData(true);
    try {
      const status = await api.status();
      if (snapshotSeqRef.current !== seq) return;
      // Commit authoritative status immediately so active_pauses / Resume never lock out.
      setData((prev) => ({ ...prev, status }));

      if (status.agent_count === 0) {
        const configSnapshot = await api.getConfig().catch(() => null);
        if (snapshotSeqRef.current !== seq) return;
        setData((prev) => ({
          ...EMPTY_DATA,
          status,
          configSnapshot,
          pulseEvents: prev.pulseEvents,
        }));
        setLastSyncedAt(Date.now());
        return;
      }

      const rethrowUnauthorized = <T,>(fallback: T) => (err: unknown): T => {
        if (err instanceof AdminApiError && err.status === 401) throw err;
        return fallback;
      };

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
        repoFilesRes,
        repoLogRes,
      ] = await Promise.all([
        api
          .callAction<{ agents: AgentItem[] }>("agent.list", { limit: 100 })
          .catch(rethrowUnauthorized<{ agents: AgentItem[] } | null>(null)),
        api
          .callAction<{ channels: ChannelItem[] }>("collab.list_channels", { limit: 100 })
          .catch(rethrowUnauthorized<{ channels: ChannelItem[] } | null>(null)),
        api
          .callAction<{ items: WorkItem[] }>("work.list", { concise: false, limit: 100 })
          .catch(rethrowUnauthorized<{ items: WorkItem[] } | null>(null)),
        api.listShifts(undefined, 40).catch(rethrowUnauthorized({ shifts: [] })),
        api
          .callAction<{ policies: PolicyItem[] }>("policy.list", { limit: 100 })
          .catch(rethrowUnauthorized({ policies: [] })),
        api
          .callAction<{ timers: TimerItem[] }>("timer.list", { limit: 100 })
          .catch(rethrowUnauthorized({ timers: [] })),
        api
          .callAction<{ accounts: LedgerAccountItem[] }>("ledger.accounts", { mode: "list" })
          .catch(rethrowUnauthorized({ accounts: [] })),
        api
          .callAction<{ transactions: LedgerTxItem[] }>("ledger.transactions", { limit: 100 })
          .catch(rethrowUnauthorized({ transactions: [] })),
        api
          .callAction<TrialBalanceReport>("ledger.report", { kind: "trial_balance" })
          .catch(rethrowUnauthorized<TrialBalanceReport | null>(null)),
        api
          .callAction<IncomeStatementReport>("ledger.report", { kind: "income_statement" })
          .catch(rethrowUnauthorized<IncomeStatementReport | null>(null)),
        api
          .callAction<{
            total_records: number;
            total_input_tokens: number;
            total_output_tokens: number;
            total_api_cost_minor: number;
          }>("usage.report", { mode: "summary" })
          .catch(rethrowUnauthorized(null)),
        api
          .callAction<{ records: UsageRecordItem[] }>("usage.report", { mode: "raw", limit: 100 })
          .catch(rethrowUnauthorized({ records: [] })),
        api.listConnectors().catch(rethrowUnauthorized({ connectors: [] })),
        api.listConnectorCatalog().catch(rethrowUnauthorized({ adapters: [] })),
        api
          .callAction<{ outbox: OutboxItem[] }>("outbox.list", { limit: 100 })
          .catch(rethrowUnauthorized({ outbox: [] })),
        api
          .callAction<{ entries: AuditEntryItem[] }>("audit.list", { limit: 100 })
          .catch(rethrowUnauthorized({ entries: [] })),
        api.getConfig().catch(rethrowUnauthorized(null)),
        api.listRepoFiles("main", "").catch(rethrowUnauthorized({ files: [] })),
        api.listRepoLog(20, "", "main").catch(rethrowUnauthorized({ commits: [] })),
      ]);

      if (snapshotSeqRef.current !== seq) return;

      const channels = channelsRes?.channels ?? null;
      let channelMessages: Record<string, MessageItem[]> | null = null;
      if (channels !== null) {
        const validChannelIds = new Set(channels.map((ch) => ch.channel_id));
        const channelsToFetch = Array.from(
          new Set([
            ...channels.slice(0, 6).map((ch) => ch.channel_id),
            ...Array.from(loadedChannelIdsRef.current).filter((id) => validChannelIds.has(id)),
          ]),
        );
        const messageEntries = await Promise.all(
          channelsToFetch.map(async (channelId) => {
            const res = await api
              .callAction<{ messages: MessageItem[] }>("collab.read", {
                channel_id: channelId,
                mode: "history",
                limit: 40,
              })
              .catch(rethrowUnauthorized({ messages: [] }));
            return [channelId, res.messages ?? []] as const;
          }),
        );
        if (snapshotSeqRef.current !== seq) return;
        channelMessages = Object.fromEntries(messageEntries);
      }

      setData((prev) => ({
        status,
        agents: agentsRes ? agentsRes.agents ?? [] : prev.agents,
        channels: channels ?? prev.channels,
        channelMessages: channelMessages ?? prev.channelMessages,
        workItems: workRes ? workRes.items ?? [] : prev.workItems,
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
        repoFiles: repoFilesRes.files ?? [],
        repoCommits: repoLogRes.commits ?? [],
        pulseEvents: prev.pulseEvents,
      }));
      setLastSyncedAt(Date.now());
    } finally {
      if (snapshotSeqRef.current === seq) {
        setLoadingData(false);
      }
    }
  }, []);

  const handleUnauthorized = useCallback(() => {
    snapshotSeqRef.current += 1;
    setConnected(false);
    setToken("");
    setSseState("disconnected");
    setData(EMPTY_DATA);
    setActiveAppView(null);
    setConnectionError("Session access ended (HTTP 401). Sign in again to continue.");
  }, []);

  const refreshAll = useCallback(async () => {
    if (!client) return;
    try {
      await fetchSnapshot(client);
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 401) {
        handleUnauthorized();
      } else {
        pushToast(err instanceof Error ? err.message : "Could not refresh company state.");
      }
    }
  }, [client, fetchSnapshot, handleUnauthorized, pushToast]);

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
    [fetchSnapshot],
  );

  const disconnect = useCallback(() => {
    setConnected(false);
    setToken("");
    setSseState("disconnected");
    setData(EMPTY_DATA);
    setConnectionError(null);
    setActiveAppView(null);
    setWorkspaceState("company");
  }, []);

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
        // Stay on ConnectionScreen so the operator can choose target or enter token.
      }
    })();
  }, [baseUrl, fetchSnapshot]);

  // Coalesced live SSE stream (200ms micro-batch + mandatory resync on reconnecting -> live)
  const debounceTimer = useRef<number | null>(null);
  useEffect(() => {
    if (!connected || !client) return;
    const stop = subscribeAdminEvents({
      baseUrl,
      token,
      onUnauthorized: handleUnauthorized,
      onStateChange: (nextState) => {
        const prev = prevSseStateRef.current;
        prevSseStateRef.current = nextState;
        setSseState(nextState);
        if (prev === "reconnecting" && nextState === "live") {
          void fetchSnapshot(client).catch((err) => {
            if (err instanceof AdminApiError && err.status === 401) {
              handleUnauthorized();
            }
          });
        }
      },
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
          void fetchSnapshot(client).catch((err) => {
            if (err instanceof AdminApiError && err.status === 401) {
              handleUnauthorized();
            }
          });
        }, 220);
      },
    });
    return () => {
      stop();
      if (debounceTimer.current !== null) {
        window.clearTimeout(debounceTimer.current);
        debounceTimer.current = null;
      }
    };
  }, [connected, client, baseUrl, token, fetchSnapshot, handleUnauthorized]);

  const value = useMemo<CompanyContextValue>(
    () => ({
      baseUrl,
      token,
      connected,
      connecting,
      connectionError,
      sseState,
      lastSyncedAt,
      lastVisitAt,
      digestDismissed,
      appearance,
      workspace,
      activeAppView,
      client,
      data,
      loadingData,
      toasts,
      directCeoOpen,
      directCeoPrefill,
      connectAppOpen,
      inspectedAgentId,
      inspectedRepoPath,
      setWorkspace,
      openAppView,
      openDirectCeo,
      closeDirectCeo,
      openConnectApp,
      closeConnectApp,
      openEmployeeDesk,
      closeEmployeeDesk,
      openRepoFile,
      clearInspectedRepoPath,
      loadChannelMessages,
      dismissDigest,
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
      lastSyncedAt,
      lastVisitAt,
      digestDismissed,
      appearance,
      workspace,
      activeAppView,
      client,
      data,
      loadingData,
      toasts,
      directCeoOpen,
      directCeoPrefill,
      connectAppOpen,
      inspectedAgentId,
      inspectedRepoPath,
      setWorkspace,
      openAppView,
      openDirectCeo,
      closeDirectCeo,
      openConnectApp,
      closeConnectApp,
      openEmployeeDesk,
      closeEmployeeDesk,
      openRepoFile,
      clearInspectedRepoPath,
      loadChannelMessages,
      dismissDigest,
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
