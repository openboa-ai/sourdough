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
  loadSavedCompanies,
  saveAppearance,
  saveBaseUrl,
  upsertSavedCompany,
} from "../api/connection";
import {
  notifyDesktopWatchTarget,
  readDesktopToken,
  reportDesktopOverview,
  saveDesktopToken,
  subscribeDesktopEvents,
} from "../api/desktopBridge";
import { subscribeAdminEvents, type SseConnectionState } from "../api/sse";
import type {
  ActiveAppView,
  AdminOverview,
  AdminStatus,
  AgentItem,
  AppearanceMode,
  AuditEntryItem,
  BoardDigest,
  BriefingItem,
  ChannelItem,
  ConfigSnapshot,
  ConnectorCatalogEntry,
  ConnectorItem,
  FullscreenInspector,
  InboxItem,
  IncomeStatementReport,
  LedgerAccountItem,
  LedgerTxItem,
  MessageItem,
  OutboxItem,
  PolicyBindingItem,
  PolicyItem,
  RepoBranchItem,
  RepoCommitItem,
  RepoFileEntry,
  SavedCompanyEntry,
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
  createGoal?: boolean;
}

export interface CompanyDataState {
  status: AdminStatus | null;
  overview: AdminOverview | null;
  digest: BoardDigest | null;
  agents: AgentItem[];
  channels: ChannelItem[];
  channelMessages: Record<string, MessageItem[]>;
  briefings: BriefingItem[];
  briefingsNextCursor: string | null;
  workItems: WorkItem[];
  workNextCursor: string | null;
  shifts: ShiftItem[];
  shiftsNextCursor: string | null;
  inboxItems: InboxItem[];
  policies: PolicyItem[];
  policyBindings: PolicyBindingItem[];
  timers: TimerItem[];
  accounts: LedgerAccountItem[];
  transactions: LedgerTxItem[];
  txNextCursor: string | null;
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
  auditNextCursor: string | null;
  configSnapshot: ConfigSnapshot | null;
  repoFiles: RepoFileEntry[];
  repoCommits: RepoCommitItem[];
  repoBranches: RepoBranchItem[];
  pulseEvents: SsePulseEvent[];
}

const EMPTY_DATA: CompanyDataState = {
  status: null,
  overview: null,
  digest: null,
  agents: [],
  channels: [],
  channelMessages: {},
  briefings: [],
  briefingsNextCursor: null,
  workItems: [],
  workNextCursor: null,
  shifts: [],
  shiftsNextCursor: null,
  inboxItems: [],
  policies: [],
  policyBindings: [],
  timers: [],
  accounts: [],
  transactions: [],
  txNextCursor: null,
  trialBalance: null,
  incomeStatement: null,
  usageSummary: null,
  usageRecords: [],
  connectors: [],
  catalog: [],
  outbox: [],
  auditEntries: [],
  auditNextCursor: null,
  configSnapshot: null,
  repoFiles: [],
  repoCommits: [],
  repoBranches: [],
  pulseEvents: [],
};

/**
 * Single atomic server-side Board approval (REQ-UI-02).
 * Verifies CAS version + merges any linked work/* branch BEFORE marking status="done".
 */
export async function approveWorkProposal(
  client: SourdoughAdminClient,
  item: WorkItem,
): Promise<{ publishedBranch: string | null; unblockedWorkIds: string[] }> {
  const res = await client.approveWork(item.work_id, item.version, `Board merge: ${item.title}`);
  return {
    publishedBranch: res.merged_branch,
    unblockedWorkIds: res.unblocked_work_ids ?? [],
  };
}

interface CompanyContextValue {
  baseUrl: string;
  token: string;
  savedCompanies: SavedCompanyEntry[];
  connected: boolean;
  connecting: boolean;
  connectionError: string | null;
  sseState: SseConnectionState;
  lastSyncedAt: number | null;
  digestAcknowledged: boolean;
  appearance: AppearanceMode;
  workspace: WorkspaceId;
  activeAppView: ActiveAppView | null;
  fullscreenInspector: FullscreenInspector | null;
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
  openDiffReview: (workId: string) => void;
  openShiftTrace: (shiftId: string, agentId?: string) => void;
  openCharterAuthority: (agentId?: string) => void;
  closeFullscreenInspector: () => void;
  openRepoFile: (path: string) => void;
  clearInspectedRepoPath: () => void;
  loadChannelMessages: (channelId: string) => Promise<MessageItem[]>;
  loadMoreWork: () => Promise<void>;
  loadMoreShifts: () => Promise<void>;
  loadMoreBriefings: () => Promise<void>;
  loadMoreAudit: () => Promise<void>;
  acknowledgeDigest: () => Promise<void>;
  toggleAppearance: () => void;
  connect: (url: string, bearerToken: string) => Promise<boolean>;
  switchCompany: (url: string) => Promise<void>;
  disconnect: () => void;
  refreshAll: () => Promise<void>;
  pushToast: (message: string) => void;
  dismissToast: (id: string) => void;
}

const CompanyContext = createContext<CompanyContextValue | null>(null);

function rethrowUnauthorized<T>(fallback: T): (err: unknown) => T {
  return (err: unknown) => {
    if (err instanceof AdminApiError && err.status === 401) throw err;
    return fallback;
  };
}

export function CompanyProvider({ children }: { children: ReactNode }) {
  const [baseUrl, setBaseUrl] = useState<string>(() => detectDefaultBaseUrl());
  const [token, setToken] = useState<string>("");
  const [savedCompanies, setSavedCompanies] = useState<SavedCompanyEntry[]>(() =>
    loadSavedCompanies(),
  );
  const [connected, setConnected] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const [sseState, setSseState] = useState<SseConnectionState>("disconnected");
  const [lastSyncedAt, setLastSyncedAt] = useState<number | null>(null);
  const [digestAcknowledged, setDigestAcknowledged] = useState(false);
  const [appearance, setAppearance] = useState<AppearanceMode>(() => loadAppearance());
  const [workspace, setWorkspaceState] = useState<WorkspaceId>("company");
  const [activeAppView, setActiveAppView] = useState<ActiveAppView | null>(null);
  const [fullscreenInspector, setFullscreenInspector] = useState<FullscreenInspector | null>(null);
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
  const activeInstanceIdRef = useRef<string | null>(null);
  const pendingTopicsRef = useRef<Set<string>>(new Set());

  const client = useMemo(
    () => (connected ? new SourdoughAdminClient(baseUrl, token) : null),
    [connected, baseUrl, token],
  );

  const resetInstanceState = useCallback(() => {
    loadedChannelIdsRef.current.clear();
    setData(EMPTY_DATA);
    setActiveAppView(null);
    setFullscreenInspector(null);
    setInspectedAgentId(null);
    setInspectedRepoPath(null);
    setDigestAcknowledged(false);
  }, []);

  const setWorkspace = useCallback((ws: WorkspaceId) => {
    setFullscreenInspector(null);
    setWorkspaceState(ws);
    if (ws !== "app") {
      setActiveAppView(null);
    }
  }, []);

  const openAppView = useCallback((connectorName: string, viewId: string) => {
    setFullscreenInspector(null);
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

  const openDiffReview = useCallback((workId: string) => {
    setInspectedAgentId(null);
    setFullscreenInspector({ kind: "diff", workId });
  }, []);

  const openShiftTrace = useCallback((shiftId: string, agentId?: string) => {
    setInspectedAgentId(null);
    setFullscreenInspector({ kind: "trace", shiftId, agentId });
  }, []);

  const openCharterAuthority = useCallback((agentId?: string) => {
    setInspectedAgentId(null);
    setFullscreenInspector({ kind: "authority", agentId });
  }, []);

  const closeFullscreenInspector = useCallback(() => setFullscreenInspector(null), []);

  const openRepoFile = useCallback((path: string) => {
    setFullscreenInspector(null);
    setInspectedRepoPath(path);
    setWorkspaceState("repository");
  }, []);

  const clearInspectedRepoPath = useCallback(() => {
    setInspectedRepoPath(null);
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

  const loadChannelMessages = useCallback(
    async (channelId: string): Promise<MessageItem[]> => {
      if (!client || !channelId) return [];
      loadedChannelIdsRef.current.add(channelId);
      const res = await client
        .callAction<{ messages: MessageItem[] }>("collab.read", {
          channel_id: channelId,
          mode: "history",
          limit: 50,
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

  const acknowledgeDigest = useCallback(async () => {
    if (!client) return;
    try {
      const ack = await client.ackBoardVisit();
      setDigestAcknowledged(true);
      const nextDigest = await client.getDigest(ack.ack_at_ns).catch(() => null);
      setData((prev) => ({
        ...prev,
        digest: nextDigest ?? prev.digest,
        overview: prev.overview
          ? { ...prev.overview, board_ack_at_ns: ack.ack_at_ns }
          : prev.overview,
      }));
      pushToast("Acknowledged away digest watermark.");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not acknowledge digest.");
    }
  }, [client, pushToast]);

  const fetchSnapshot = useCallback(
    async (api: SourdoughAdminClient) => {
      const seq = ++snapshotSeqRef.current;
      setLoadingData(true);
      try {
        const status = await api.status();
        if (snapshotSeqRef.current !== seq) return;

        // Instance-ID scoped cache reset on company switch (REQ-UI-10)
        if (
          activeInstanceIdRef.current !== null &&
          activeInstanceIdRef.current !== status.instance_id
        ) {
          resetInstanceState();
        }
        activeInstanceIdRef.current = status.instance_id;
        setData((prev) => ({ ...prev, status }));

        if (status.agent_count === 0) {
          const [configSnapshot, overview] = await Promise.all([
            api.getConfig().catch(() => null),
            api.getOverview().catch(() => null),
          ]);
          if (snapshotSeqRef.current !== seq) return;
          setSavedCompanies(
            upsertSavedCompany(
              api.baseUrl,
              overview?.company_name || status.instance_id,
              status.instance_id,
            ),
          );
          setData((prev) => ({
            ...EMPTY_DATA,
            status,
            overview,
            configSnapshot,
            pulseEvents: prev.pulseEvents,
          }));
          setLastSyncedAt(Date.now());
          return;
        }

        const [
          overviewRes,
          digestRes,
          agentsRes,
          channelsRes,
          briefingsRes,
          workRes,
          shiftsRes,
          inboxRes,
          policiesRes,
          bindingsRes,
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
          repoBranchesRes,
        ] = await Promise.all([
          api.getOverview().catch(rethrowUnauthorized<AdminOverview | null>(null)),
          api.getDigest().catch(rethrowUnauthorized<BoardDigest | null>(null)),
          api
            .callAction<{ agents: AgentItem[] }>("agent.list", { limit: 100 })
            .catch(rethrowUnauthorized<{ agents: AgentItem[] } | null>(null)),
          api
            .callAction<{ channels: ChannelItem[] }>("collab.list_channels", { limit: 100 })
            .catch(rethrowUnauthorized<{ channels: ChannelItem[] } | null>(null)),
          api
            .listBriefings({ limit: 25 })
            .catch(
              rethrowUnauthorized<{ briefings: BriefingItem[]; next_cursor: string | null }>({
                briefings: [],
                next_cursor: null,
              }),
            ),
          api
            .callAction<{ items: WorkItem[]; next_cursor?: string | null }>("work.list", {
              concise: false,
              limit: 60,
            })
            .catch(
              rethrowUnauthorized<{ items: WorkItem[]; next_cursor?: string | null } | null>(null),
            ),
          api
            .listShifts(undefined, 40)
            .catch(
              rethrowUnauthorized<{ shifts: ShiftItem[]; next_cursor?: string | null }>({
                shifts: [],
                next_cursor: null,
              }),
            ),
          api.listInbox({ limit: 100 }).catch(rethrowUnauthorized<{ items: InboxItem[] }>({ items: [] })),
          api
            .callAction<{ policies: PolicyItem[] }>("policy.list", {
              include_statements: true,
              limit: 100,
            })
            .catch(rethrowUnauthorized({ policies: [] })),
          api
            .callAction<{ bindings: PolicyBindingItem[] }>("policy.list", { mode: "bindings" })
            .catch(rethrowUnauthorized({ bindings: [] })),
          api
            .callAction<{ timers: TimerItem[] }>("timer.list", { limit: 100 })
            .catch(rethrowUnauthorized({ timers: [] })),
          api
            .callAction<{ accounts: LedgerAccountItem[] }>("ledger.accounts", { mode: "list" })
            .catch(rethrowUnauthorized({ accounts: [] })),
          api
            .callAction<{ transactions: LedgerTxItem[]; next_cursor?: string | null }>(
              "ledger.transactions",
              { limit: 60 },
            )
            .catch(rethrowUnauthorized({ transactions: [], next_cursor: null })),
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
            .callAction<{ records: UsageRecordItem[] }>("usage.report", {
              mode: "raw",
              limit: 200,
            })
            .catch(rethrowUnauthorized({ records: [] })),
          api.listConnectors().catch(rethrowUnauthorized({ connectors: [] })),
          api.listConnectorCatalog().catch(rethrowUnauthorized({ adapters: [] })),
          api
            .callAction<{ outbox: OutboxItem[] }>("outbox.list", { limit: 100 })
            .catch(rethrowUnauthorized({ outbox: [] })),
          api
            .callAction<{ entries: AuditEntryItem[]; next_cursor?: string | null }>("audit.list", {
              limit: 60,
            })
            .catch(rethrowUnauthorized({ entries: [], next_cursor: null })),
          api.getConfig().catch(rethrowUnauthorized(null)),
          api.listRepoFiles("main", "").catch(rethrowUnauthorized({ files: [] })),
          api.listRepoLog(30, "", "main").catch(rethrowUnauthorized({ commits: [] })),
          api
            .listRepoBranches()
            .catch(rethrowUnauthorized<{ prefix: string; branches: RepoBranchItem[] }>({ prefix: "", branches: [] })),
        ]);

        if (snapshotSeqRef.current !== seq) return;

        setSavedCompanies(
          upsertSavedCompany(
            api.baseUrl,
            overviewRes?.company_name || status.instance_id,
            status.instance_id,
          ),
        );
        void notifyDesktopWatchTarget(
          api.baseUrl,
          status.instance_id,
          overviewRes?.company_name || status.instance_id,
        );
        if (overviewRes) {
          void reportDesktopOverview(overviewRes);
        }

        const channels = channelsRes?.channels ?? null;
        let channelMessages: Record<string, MessageItem[]> | null = null;
        if (channels !== null) {
          const validChannelIds = new Set(channels.map((ch) => ch.channel_id));
          const channelsToFetch = Array.from(
            new Set([
              ...channels.slice(0, 4).map((ch) => ch.channel_id),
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
          overview: overviewRes ?? prev.overview,
          digest: digestRes ?? prev.digest,
          agents: agentsRes ? agentsRes.agents ?? [] : prev.agents,
          channels: channels ?? prev.channels,
          channelMessages: channelMessages ?? prev.channelMessages,
          briefings: briefingsRes.briefings ?? [],
          briefingsNextCursor: briefingsRes.next_cursor ?? null,
          workItems: workRes ? workRes.items ?? [] : prev.workItems,
          workNextCursor: workRes?.next_cursor ?? null,
          shifts: shiftsRes.shifts ?? [],
          shiftsNextCursor: shiftsRes.next_cursor ?? null,
          inboxItems: inboxRes.items ?? [],
          policies: policiesRes.policies ?? [],
          policyBindings: bindingsRes.bindings ?? [],
          timers: timersRes.timers ?? [],
          accounts: accountsRes.accounts ?? [],
          transactions: txRes.transactions ?? [],
          txNextCursor: txRes.next_cursor ?? null,
          trialBalance: tbRes,
          incomeStatement: isRes,
          usageSummary: usageSumRes,
          usageRecords: usageRawRes.records ?? [],
          connectors: connRes.connectors ?? [],
          catalog: catRes.adapters ?? [],
          outbox: outboxRes.outbox ?? [],
          auditEntries: auditRes.entries ?? [],
          auditNextCursor: auditRes.next_cursor ?? null,
          configSnapshot: configRes,
          repoFiles: repoFilesRes.files ?? [],
          repoCommits: repoLogRes.commits ?? [],
          repoBranches: repoBranchesRes.branches ?? [],
          pulseEvents: prev.pulseEvents,
        }));
        setLastSyncedAt(Date.now());
      } finally {
        if (snapshotSeqRef.current === seq) {
          setLoadingData(false);
        }
      }
    },
    [resetInstanceState],
  );

  // Topic-scoped SSE invalidation (REQ-UI-05 — eliminates 25-request refetch storms!)
  const refreshTopics = useCallback(
    async (api: SourdoughAdminClient, topics: Set<string>) => {
      if (topics.has("sse.replay_gap")) {
        await fetchSnapshot(api);
        return;
      }
      const patch: Partial<CompanyDataState> = {};
      const tasks: Array<Promise<void>> = [];

      const needOverview = true;
      if (needOverview) {
        tasks.push(
          Promise.all([
            api.getOverview().catch(rethrowUnauthorized<AdminOverview | null>(null)),
            api.getDigest().catch(rethrowUnauthorized<BoardDigest | null>(null)),
          ]).then(([ov, dg]) => {
            if (ov) patch.overview = ov;
            if (dg) patch.digest = dg;
          }),
        );
      }
      const hasPrefix = (prefixes: string[]) =>
        Array.from(topics).some((t) => prefixes.some((p) => t.startsWith(p)));

      if (hasPrefix(["company.paused", "company.resumed"])) {
        tasks.push(
          api.status().then((st) => {
            patch.status = st;
          }),
        );
      }
      if (hasPrefix(["shift.", "board.steer", "agent.sync_conflict"])) {
        tasks.push(
          Promise.all([
            api.listShifts(undefined, 40).catch(rethrowUnauthorized({ shifts: [], next_cursor: null })),
            api.listInbox({ limit: 100 }).catch(rethrowUnauthorized({ items: [] })),
            api
              .callAction<{ records: UsageRecordItem[] }>("usage.report", {
                mode: "raw",
                limit: 200,
              })
              .catch(rethrowUnauthorized({ records: [] })),
            api
              .callAction<{
                total_records: number;
                total_input_tokens: number;
                total_output_tokens: number;
                total_api_cost_minor: number;
              }>("usage.report", { mode: "summary" })
              .catch(rethrowUnauthorized(null)),
          ]).then(([sh, inb, ur, us]) => {
            patch.shifts = sh.shifts;
            patch.shiftsNextCursor = sh.next_cursor ?? null;
            patch.inboxItems = inb.items;
            patch.usageRecords = ur.records;
            if (us) patch.usageSummary = us;
          }),
        );
      }
      if (hasPrefix(["work.", "company.published"])) {
        tasks.push(
          Promise.all([
            api
              .callAction<{ items: WorkItem[]; next_cursor?: string | null }>("work.list", {
                concise: false,
                limit: 60,
              })
              .catch(rethrowUnauthorized(null)),
            api.listRepoBranches().catch(rethrowUnauthorized({ prefix: "", branches: [] })),
          ]).then(([wk, br]) => {
            if (wk) {
              patch.workItems = wk.items;
              patch.workNextCursor = wk.next_cursor ?? null;
            }
            patch.repoBranches = br.branches;
          }),
        );
      }
      if (hasPrefix(["company.published", "agent.sync_conflict"])) {
        tasks.push(
          Promise.all([
            api.listRepoFiles("main", "").catch(rethrowUnauthorized({ files: [] })),
            api.listRepoLog(30, "", "main").catch(rethrowUnauthorized({ commits: [] })),
          ]).then(([rf, rl]) => {
            patch.repoFiles = rf.files;
            patch.repoCommits = rl.commits;
          }),
        );
      }
      if (hasPrefix(["message."])) {
        tasks.push(
          api
            .listBriefings({ limit: 25 })
            .catch(rethrowUnauthorized({ briefings: [], next_cursor: null }))
            .then((b) => {
              patch.briefings = b.briefings;
              patch.briefingsNextCursor = b.next_cursor;
            }),
        );
      }
      if (hasPrefix(["agent.", "policy."])) {
        tasks.push(
          Promise.all([
            api
              .callAction<{ agents: AgentItem[] }>("agent.list", { limit: 100 })
              .catch(rethrowUnauthorized(null)),
            api
              .callAction<{ policies: PolicyItem[] }>("policy.list", {
                include_statements: true,
                limit: 100,
              })
              .catch(rethrowUnauthorized(null)),
            api
              .callAction<{ bindings: PolicyBindingItem[] }>("policy.list", { mode: "bindings" })
              .catch(rethrowUnauthorized(null)),
          ]).then(([ag, pl, bd]) => {
            if (ag) patch.agents = ag.agents;
            if (pl) patch.policies = pl.policies;
            if (bd) patch.policyBindings = bd.bindings;
          }),
        );
      }
      if (hasPrefix(["ledger."])) {
        tasks.push(
          Promise.all([
            api
              .callAction<{ accounts: LedgerAccountItem[] }>("ledger.accounts", { mode: "list" })
              .catch(rethrowUnauthorized(null)),
            api
              .callAction<{ transactions: LedgerTxItem[]; next_cursor?: string | null }>(
                "ledger.transactions",
                { limit: 60 },
              )
              .catch(rethrowUnauthorized(null)),
            api
              .callAction<TrialBalanceReport>("ledger.report", { kind: "trial_balance" })
              .catch(rethrowUnauthorized(null)),
            api
              .callAction<IncomeStatementReport>("ledger.report", { kind: "income_statement" })
              .catch(rethrowUnauthorized(null)),
          ]).then(([ac, tx, tb, is]) => {
            if (ac) patch.accounts = ac.accounts;
            if (tx) {
              patch.transactions = tx.transactions;
              patch.txNextCursor = tx.next_cursor ?? null;
            }
            if (tb) patch.trialBalance = tb;
            if (is) patch.incomeStatement = is;
          }),
        );
      }
      if (hasPrefix(["connector."])) {
        tasks.push(
          Promise.all([
            api.listConnectors().catch(rethrowUnauthorized(null)),
            api
              .callAction<{ outbox: OutboxItem[] }>("outbox.list", { limit: 100 })
              .catch(rethrowUnauthorized(null)),
          ]).then(([cn, ob]) => {
            if (cn) patch.connectors = cn.connectors;
            if (ob) patch.outbox = ob.outbox;
          }),
        );
      }

      await Promise.all(tasks);
      setData((prev) => ({ ...prev, ...patch }));
      setLastSyncedAt(Date.now());
    },
    [fetchSnapshot],
  );

  const loadMoreWork = useCallback(async () => {
    if (!client || !data.workNextCursor) return;
    const res = await client.callAction<{ items: WorkItem[]; next_cursor?: string | null }>(
      "work.list",
      { concise: false, limit: 60, cursor: data.workNextCursor },
    );
    setData((prev) => ({
      ...prev,
      workItems: [...prev.workItems, ...(res.items ?? [])],
      workNextCursor: res.next_cursor ?? null,
    }));
  }, [client, data.workNextCursor]);

  const loadMoreShifts = useCallback(async () => {
    if (!client || !data.shiftsNextCursor) return;
    const res = await client.listShifts(undefined, 40, { cursor: data.shiftsNextCursor });
    setData((prev) => ({
      ...prev,
      shifts: [...prev.shifts, ...(res.shifts ?? [])],
      shiftsNextCursor: res.next_cursor ?? null,
    }));
  }, [client, data.shiftsNextCursor]);

  const loadMoreBriefings = useCallback(async () => {
    if (!client || !data.briefingsNextCursor) return;
    const res = await client.listBriefings({ limit: 25, cursor: data.briefingsNextCursor });
    setData((prev) => ({
      ...prev,
      briefings: [...prev.briefings, ...(res.briefings ?? [])],
      briefingsNextCursor: res.next_cursor ?? null,
    }));
  }, [client, data.briefingsNextCursor]);

  const loadMoreAudit = useCallback(async () => {
    if (!client || !data.auditNextCursor) return;
    const res = await client.callAction<{ entries: AuditEntryItem[]; next_cursor?: string | null }>(
      "audit.list",
      { limit: 60, cursor: data.auditNextCursor },
    );
    setData((prev) => ({
      ...prev,
      auditEntries: [...prev.auditEntries, ...(res.entries ?? [])],
      auditNextCursor: res.next_cursor ?? null,
    }));
  }, [client, data.auditNextCursor]);

  const handleUnauthorized = useCallback(() => {
    snapshotSeqRef.current += 1;
    setConnected(false);
    setToken("");
    setSseState("disconnected");
    resetInstanceState();
    setConnectionError("Session access ended (HTTP 401). Sign in again to continue.");
  }, [resetInstanceState]);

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
        const st = await probe.status();
        if (activeInstanceIdRef.current && activeInstanceIdRef.current !== st.instance_id) {
          resetInstanceState();
        }
        if (bearerToken) {
          void saveDesktopToken(st.instance_id, bearerToken);
        }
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
    [fetchSnapshot, resetInstanceState],
  );

  const switchCompany = useCallback(
    async (url: string) => {
      if (url === baseUrl && connected) return;
      resetInstanceState();
      const saved = savedCompanies.find((entry) => entry.baseUrl === url);
      const cachedToken = saved?.instanceId ? (await readDesktopToken(saved.instanceId)) ?? "" : "";
      const ok = await connect(url, cachedToken);
      if (!ok) {
        setBaseUrl(url);
        setConnected(false);
        setToken("");
      }
    },
    [baseUrl, connected, connect, resetInstanceState, savedCompanies],
  );

  const disconnect = useCallback(() => {
    snapshotSeqRef.current += 1;
    activeInstanceIdRef.current = null;
    setConnected(false);
    setToken("");
    setSseState("disconnected");
    resetInstanceState();
    setConnectionError(null);
    setWorkspaceState("company");
  }, [resetInstanceState]);

  const autoAttempted = useRef(false);
  useEffect(() => {
    if (autoAttempted.current) return;
    autoAttempted.current = true;
    void (async () => {
      const saved = loadSavedCompanies().find((entry) => entry.baseUrl === baseUrl);
      const storedToken = saved?.instanceId ? (await readDesktopToken(saved.instanceId)) ?? "" : "";
      const probe = new SourdoughAdminClient(baseUrl, storedToken);
      try {
        await probe.health();
        await probe.status();
        if (storedToken) setToken(storedToken);
        setConnected(true);
        await fetchSnapshot(probe);
      } catch {
        // Stay on ConnectionScreen so the operator can choose target or enter token.
      }
    })();
  }, [baseUrl, fetchSnapshot]);

  // Listen for Native Desktop tray commands (Sync now / Switch company)
  useEffect(() => {
    return subscribeDesktopEvents({
      onSync: () => {
        if (client && connected) {
          void fetchSnapshot(client);
        }
      },
      onSwitchCompany: () => {
        disconnect();
      },
    });
  }, [client, connected, fetchSnapshot, disconnect]);

  // Topic-scoped SSE stream + mandatory resync on reconnecting -> live or sse.replay_gap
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
        pendingTopicsRef.current.add(ev.event_type);
        if (debounceTimer.current !== null) {
          window.clearTimeout(debounceTimer.current);
        }
        debounceTimer.current = window.setTimeout(() => {
          const topics = new Set(pendingTopicsRef.current);
          pendingTopicsRef.current.clear();
          void refreshTopics(client, topics).catch((err) => {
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
      pendingTopicsRef.current.clear();
    };
  }, [connected, client, baseUrl, token, fetchSnapshot, refreshTopics, handleUnauthorized]);

  const value = useMemo<CompanyContextValue>(
    () => ({
      baseUrl,
      token,
      savedCompanies,
      connected,
      connecting,
      connectionError,
      sseState,
      lastSyncedAt,
      digestAcknowledged,
      appearance,
      workspace,
      activeAppView,
      fullscreenInspector,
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
      openDiffReview,
      openShiftTrace,
      openCharterAuthority,
      closeFullscreenInspector,
      openRepoFile,
      clearInspectedRepoPath,
      loadChannelMessages,
      loadMoreWork,
      loadMoreShifts,
      loadMoreBriefings,
      loadMoreAudit,
      acknowledgeDigest,
      toggleAppearance,
      connect,
      switchCompany,
      disconnect,
      refreshAll,
      pushToast,
      dismissToast,
    }),
    [
      baseUrl,
      token,
      savedCompanies,
      connected,
      connecting,
      connectionError,
      sseState,
      lastSyncedAt,
      digestAcknowledged,
      appearance,
      workspace,
      activeAppView,
      fullscreenInspector,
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
      openDiffReview,
      openShiftTrace,
      openCharterAuthority,
      closeFullscreenInspector,
      openRepoFile,
      clearInspectedRepoPath,
      loadChannelMessages,
      loadMoreWork,
      loadMoreShifts,
      loadMoreBriefings,
      loadMoreAudit,
      acknowledgeDigest,
      toggleAppearance,
      connect,
      switchCompany,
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
