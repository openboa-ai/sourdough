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
import {
  QueryClientContext,
  QueryClientProvider,
  useQueries,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { AdminApiError, isAbortError, type SourdoughAdminClient } from "../api/client";
import { notifyDesktopWatchTarget, reportDesktopOverview } from "../api/desktopBridge";
import type {
  AdminOverview,
  AdminStatus,
  AgentItem,
  AppViewSummary,
  AuditEntryItem,
  BoardDigest,
  BriefingItem,
  CompanyWidgetBlockSpec,
  ConfigSnapshot,
  ConnectorCatalogEntry,
  ConnectorItem,
  ConnectorPresetManifest,
  InboxItem,
  IncomeStatementReport,
  LedgerAccountItem,
  LedgerTxItem,
  LoadedRepoWidget,
  OutboxItem,
  PolicyBindingItem,
  PolicyItem,
  RepoBranchItem,
  RepoCommitItem,
  RepoFileEntry,
  ShiftItem,
  SsePulseEvent,
  TimerItem,
  TrialBalanceReport,
  UsageRecordItem,
  UsageSummary,
  WorkItem,
} from "../api/types";
import {
  ALL_SNAPSHOT_SLICES,
  APPROVALS_QUERY_ROOT,
  READINESS_QUERY_ROOT,
  SCORECARD_QUERY_ROOT,
  SIGNALS_QUERY_ROOT,
  SLICE_LABELS,
  SNAPSHOT_QUERY_ROOT,
  createSourdoughQueryClient,
  sliceQueryKey,
  slicesForSseTopics,
  type SnapshotSliceId,
} from "./queryKeys";

function mapAppViewSummary(view: AppViewSummary): LoadedRepoWidget {
  const blocks = Array.isArray(view.blocks)
    ? (view.blocks as unknown as CompanyWidgetBlockSpec[])
    : [];
  const manifest =
    blocks.length > 0
      ? {
          id: view.id,
          title: view.title,
          description: view.description || undefined,
          refresh_seconds: view.refresh_seconds ?? undefined,
          blocks,
        }
      : null;
  return {
    id: view.id,
    path: view.path,
    title: view.title,
    description: view.description || undefined,
    manifest,
    parseError: view.parse_error ?? undefined,
  };
}

interface PaginatedWorkSlice {
  items: WorkItem[];
  nextCursor: string | null;
}
interface PaginatedShiftsSlice {
  shifts: ShiftItem[];
  nextCursor: string | null;
}
interface PaginatedBriefingsSlice {
  briefings: BriefingItem[];
  nextCursor: string | null;
}
interface PaginatedTransactionsSlice {
  transactions: LedgerTxItem[];
  nextCursor: string | null;
}
interface PaginatedAuditSlice {
  entries: AuditEntryItem[];
  nextCursor: string | null;
}
interface CatalogSlice {
  adapters: ConnectorCatalogEntry[];
  presets: ConnectorPresetManifest[];
}

export interface CompanyDataState {
  status: AdminStatus | null;
  overview: AdminOverview | null;
  digest: BoardDigest | null;
  agents: AgentItem[];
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
  usageSummary: UsageSummary | null;
  usageRecords: UsageRecordItem[];
  connectors: ConnectorItem[];
  catalog: ConnectorCatalogEntry[];
  catalogPresets: ConnectorPresetManifest[];
  outbox: OutboxItem[];
  auditEntries: AuditEntryItem[];
  auditNextCursor: string | null;
  configSnapshot: ConfigSnapshot | null;
  repoFiles: RepoFileEntry[];
  repoWidgets: LoadedRepoWidget[];
  repoCommits: RepoCommitItem[];
  repoBranches: RepoBranchItem[];
  pulseEvents: SsePulseEvent[];
}

const FULL_COMPANY_SLICES: readonly SnapshotSliceId[] = ALL_SNAPSHOT_SLICES.filter(
  (s) => s !== "status",
);
const DAY0_SLICES: readonly SnapshotSliceId[] = ["config", "overview"];
const NON_DAY0_SLICES: readonly SnapshotSliceId[] = ALL_SNAPSHOT_SLICES.filter(
  (s) => s !== "status" && s !== "config" && s !== "overview",
);

async function fetchSliceData(
  slice: SnapshotSliceId,
  api: SourdoughAdminClient,
  signal: AbortSignal,
): Promise<unknown> {
  const reqOpts = { signal };
  switch (slice) {
    case "status":
      return api.status(reqOpts);
    case "overview":
      return api.getOverview(reqOpts);
    case "digest":
      return api.getDigest(undefined, reqOpts);
    case "agents": {
      const res = await api.callAction<{ agents?: AgentItem[] }>(
        "agent.list",
        { limit: 100 },
        reqOpts,
      );
      return res.agents ?? [];
    }
    case "briefings": {
      const res = await api.listBriefings({ limit: 25, ...reqOpts });
      return {
        briefings: res.briefings ?? [],
        nextCursor: res.next_cursor ?? null,
      } satisfies PaginatedBriefingsSlice;
    }
    case "work": {
      const res = await api.callAction<{ items?: WorkItem[]; next_cursor?: string | null }>(
        "work.list",
        { concise: false, limit: 60 },
        reqOpts,
      );
      return {
        items: res.items ?? [],
        nextCursor: res.next_cursor ?? null,
      } satisfies PaginatedWorkSlice;
    }
    case "shifts": {
      const res = await api.listShifts(undefined, 40, reqOpts);
      return {
        shifts: res.shifts ?? [],
        nextCursor: res.next_cursor ?? null,
      } satisfies PaginatedShiftsSlice;
    }
    case "inbox": {
      const res = await api.listInbox({ limit: 100, ...reqOpts });
      return res.items ?? [];
    }
    case "policies": {
      const res = await api.callAction<{ policies?: PolicyItem[] }>(
        "policy.list",
        { include_statements: true, limit: 100 },
        reqOpts,
      );
      return res.policies ?? [];
    }
    case "policyBindings": {
      const res = await api.callAction<{ bindings?: PolicyBindingItem[] }>(
        "policy.list",
        { mode: "bindings" },
        reqOpts,
      );
      return res.bindings ?? [];
    }
    case "timers": {
      const res = await api.callAction<{ timers?: TimerItem[] }>(
        "timer.list",
        { limit: 100 },
        reqOpts,
      );
      return res.timers ?? [];
    }
    case "accounts": {
      const res = await api.callAction<{ accounts?: LedgerAccountItem[] }>(
        "ledger.accounts",
        { mode: "list" },
        reqOpts,
      );
      return res.accounts ?? [];
    }
    case "transactions": {
      const res = await api.callAction<{
        transactions?: LedgerTxItem[];
        next_cursor?: string | null;
      }>("ledger.transactions", { limit: 60 }, reqOpts);
      return {
        transactions: res.transactions ?? [],
        nextCursor: res.next_cursor ?? null,
      } satisfies PaginatedTransactionsSlice;
    }
    case "trialBalance":
      return api.callAction<TrialBalanceReport>(
        "ledger.report",
        { kind: "trial_balance" },
        reqOpts,
      );
    case "incomeStatement":
      return api.callAction<IncomeStatementReport>(
        "ledger.report",
        { kind: "income_statement" },
        reqOpts,
      );
    case "usageSummary":
      return api.callAction<UsageSummary>("usage.report", { mode: "summary" }, reqOpts);
    case "usageRecords": {
      const res = await api.callAction<{ records?: UsageRecordItem[] }>(
        "usage.report",
        { mode: "raw", limit: 200 },
        reqOpts,
      );
      return res.records ?? [];
    }
    case "connectors": {
      const res = await api.listConnectors(reqOpts);
      return res.connectors ?? [];
    }
    case "catalog": {
      const res = await api.listConnectorCatalog(reqOpts);
      return {
        adapters: res.adapters ?? [],
        presets: res.presets ?? [],
      } satisfies CatalogSlice;
    }
    case "outbox": {
      const res = await api.callAction<{ outbox?: OutboxItem[] }>(
        "outbox.list",
        { limit: 100 },
        reqOpts,
      );
      return res.outbox ?? [];
    }
    case "audit": {
      const res = await api.callAction<{
        entries?: AuditEntryItem[];
        next_cursor?: string | null;
      }>("audit.list", { limit: 60 }, reqOpts);
      return {
        entries: res.entries ?? [],
        nextCursor: res.next_cursor ?? null,
      } satisfies PaginatedAuditSlice;
    }
    case "config":
      return api.getConfig(reqOpts);
    case "repoFiles": {
      const res = await api.listRepoFiles("main", "", reqOpts);
      return res.files ?? [];
    }
    case "repoCommits": {
      const res = await api.listRepoLog(30, "", "main", reqOpts);
      return res.commits ?? [];
    }
    case "repoBranches": {
      const res = await api.listRepoBranches("", reqOpts);
      return res.branches ?? [];
    }
    case "appViews": {
      const res = await api.listAppViews(reqOpts);
      return (res.views ?? []).map(mapAppViewSummary);
    }
  }
}

/**
 * Single atomic server-side Board approval.
 * Verifies CAS version and merges any linked work/* branch before marking status="done".
 */
export async function approveWorkProposal(
  client: SourdoughAdminClient,
  item: WorkItem,
): Promise<{ publishedBranch: string | null; unblockedWorkIds: string[] }> {
  const res = await client.approveWork(item.work_id, item.version, `Board merge: ${item.title}`);
  return {
    publishedBranch: res.merged_branch ?? null,
    unblockedWorkIds: res.unblocked_work_ids ?? [],
  };
}

function isCancelledQueryError(err: unknown): boolean {
  if (isAbortError(err)) return true;
  if (err instanceof Error && err.name === "CancelledError") return true;
  if (err && typeof err === "object" && "revert" in err && "silent" in err) return true;
  return false;
}

function formatSliceSyncError(
  entries: ReadonlyArray<{ slice: SnapshotSliceId; error: unknown }>,
): string | null {
  const failed = entries.filter((e) => e.error != null && !isCancelledQueryError(e.error));
  if (failed.length === 0) return null;

  const statusFail = failed.find((e) => e.slice === "status");
  if (statusFail && failed.length === 1) {
    const msg =
      statusFail.error instanceof Error ? statusFail.error.message : "Failed to refresh snapshot";
    return `Sync error (${SLICE_LABELS.status}): ${msg}. Showing last verified data.`;
  }

  const labels = failed.map((e) => SLICE_LABELS[e.slice]);
  const sample = labels.slice(0, 3).join(", ");
  const extra = labels.length > 3 ? ` (+${labels.length - 3} more)` : "";
  return `Partial sync warning: failed to refresh ${sample}${extra}. Showing last verified data.`;
}

function countQueryCacheErrors(queryClient: QueryClient): number {
  let count = 0;
  for (const slice of ALL_SNAPSHOT_SLICES) {
    const err = queryClient.getQueryState(sliceQueryKey(slice))?.error;
    if (err != null && !isCancelledQueryError(err)) {
      count += 1;
    }
  }
  return count;
}

export interface SnapshotSyncCallbacks {
  onInstanceChanged: () => void;
  onCompanyMetadata: (baseUrl: string, companyName: string, instanceId: string) => void;
}

interface SnapshotContextValue {
  data: CompanyDataState;
  loadingData: boolean;
  lastSyncedAt: number | null;
  digestAcknowledged: boolean;
  syncError: string | null;
  activeInstanceIdRef: React.MutableRefObject<string | null>;
  fetchSnapshot: (api: SourdoughAdminClient, callbacks: SnapshotSyncCallbacks) => Promise<void>;
  refreshTopics: (
    api: SourdoughAdminClient,
    topics: Set<string>,
    callbacks: SnapshotSyncCallbacks,
  ) => Promise<void>;
  acknowledgeDigest: (
    client: SourdoughAdminClient | null,
    pushToast: (msg: string) => void,
  ) => Promise<void>;
  loadMoreWork: (client: SourdoughAdminClient | null) => Promise<void>;
  loadMoreShifts: (client: SourdoughAdminClient | null) => Promise<void>;
  loadMoreBriefings: (client: SourdoughAdminClient | null) => Promise<void>;
  loadMoreAudit: (client: SourdoughAdminClient | null) => Promise<void>;
  appendPulseEvent: (ev: SsePulseEvent) => void;
  resetSnapshot: () => void;
  invalidatePendingFetches: () => void;
}

const SnapshotContext = createContext<SnapshotContextValue | null>(null);

function SnapshotProviderInner({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [loadingData, setLoadingData] = useState(false);
  const [lastSyncedAt, setLastSyncedAt] = useState<number | null>(null);
  const [digestAcknowledged, setDigestAcknowledged] = useState(false);
  const [pulseEvents, setPulseEvents] = useState<SsePulseEvent[]>([]);

  const activeApiRef = useRef<SourdoughAdminClient | null>(null);
  const snapshotSeqRef = useRef(0);
  const activeInstanceIdRef = useRef<string | null>(null);
  const inFlightSlicesRef = useRef<Map<SnapshotSliceId, Promise<unknown | null>>>(new Map());
  const sliceDirtyWhileFetchingRef = useRef<Set<SnapshotSliceId>>(new Set());

  // Subscribe reactively to all domain slices stored in TanStack QueryCache.
  // Last-known-good `data` is automatically preserved by TanStack Query across failed refetches.
  const sliceResults = useQueries({
    queries: ALL_SNAPSHOT_SLICES.map((sliceId) => ({
      queryKey: sliceQueryKey(sliceId),
      queryFn: ({ signal }: { signal: AbortSignal }) => {
        const api = activeApiRef.current;
        if (!api) {
          throw new AdminApiError(0, "aborted", "No active Control Plane connection.");
        }
        return fetchSliceData(sliceId, api, signal);
      },
      enabled: false,
      retry: false,
      staleTime: Infinity,
    })),
  });

  const invalidatePendingFetches = useCallback(() => {
    snapshotSeqRef.current += 1;
    inFlightSlicesRef.current.clear();
    sliceDirtyWhileFetchingRef.current.clear();
    void queryClient.cancelQueries({ queryKey: SNAPSHOT_QUERY_ROOT });
    void queryClient.cancelQueries({ queryKey: SCORECARD_QUERY_ROOT });
    void queryClient.cancelQueries({ queryKey: READINESS_QUERY_ROOT });
    void queryClient.cancelQueries({ queryKey: SIGNALS_QUERY_ROOT });
    void queryClient.cancelQueries({ queryKey: APPROVALS_QUERY_ROOT });
  }, [queryClient]);

  useEffect(() => invalidatePendingFetches, [invalidatePendingFetches]);

  const resetSnapshot = useCallback(() => {
    queryClient.removeQueries({ queryKey: SNAPSHOT_QUERY_ROOT });
    queryClient.removeQueries({ queryKey: SCORECARD_QUERY_ROOT });
    queryClient.removeQueries({ queryKey: READINESS_QUERY_ROOT });
    queryClient.removeQueries({ queryKey: SIGNALS_QUERY_ROOT });
    queryClient.removeQueries({ queryKey: APPROVALS_QUERY_ROOT });
    inFlightSlicesRef.current.clear();
    sliceDirtyWhileFetchingRef.current.clear();
    setDigestAcknowledged(false);
    setPulseEvents([]);
    setLastSyncedAt(null);
  }, [queryClient]);

  const appendPulseEvent = useCallback((ev: SsePulseEvent) => {
    setPulseEvents((prev) =>
      [ev, ...prev.filter((p) => p.event_id !== ev.event_id)].slice(0, 60),
    );
  }, []);

  const fetchSingleSlice = useCallback(
    async (
      slice: SnapshotSliceId,
      api: SourdoughAdminClient,
      opts?: { rethrowAll?: boolean },
    ): Promise<unknown | null> => {
      activeApiRef.current = api;
      const queryKey = sliceQueryKey(slice);
      const task = (async (): Promise<unknown | null> => {
        await queryClient.invalidateQueries({ queryKey, refetchType: "none" });
        try {
          return await queryClient.fetchQuery({
            queryKey,
            queryFn: ({ signal }) => fetchSliceData(slice, api, signal),
            staleTime: 0,
          });
        } catch (err) {
          if (isCancelledQueryError(err)) {
            return null;
          }
          if (err instanceof AdminApiError && err.status === 401) {
            throw err;
          }
          if (opts?.rethrowAll) {
            throw err;
          }
          return null;
        }
      })();
      inFlightSlicesRef.current.set(slice, task);
      try {
        return await task;
      } finally {
        if (inFlightSlicesRef.current.get(slice) === task) {
          inFlightSlicesRef.current.delete(slice);
        }
      }
    },
    [queryClient],
  );

  const acknowledgeDigest = useCallback(
    async (client: SourdoughAdminClient | null, pushToast: (msg: string) => void) => {
      if (!client) return;
      try {
        const ack = await client.ackBoardVisit();
        setDigestAcknowledged(true);
        const nextDigest = await client.getDigest(ack.ack_at_ns).catch(() => null);
        if (nextDigest) {
          queryClient.setQueryData(sliceQueryKey("digest"), nextDigest);
        }
        queryClient.setQueryData<AdminOverview | undefined>(sliceQueryKey("overview"), (prev) =>
          prev ? { ...prev, board_ack_at_ns: ack.ack_at_ns } : prev,
        );
        pushToast("Acknowledged away digest watermark.");
      } catch (err) {
        pushToast(err instanceof Error ? err.message : "Could not acknowledge digest.");
      }
    },
    [queryClient],
  );

  const fetchSnapshot = useCallback(
    async (api: SourdoughAdminClient, callbacks: SnapshotSyncCallbacks) => {
      activeApiRef.current = api;
      const seq = ++snapshotSeqRef.current;
      sliceDirtyWhileFetchingRef.current.clear();
      // Abort any superseded in-flight queries so stale resolutions cannot clobber fresh state.
      await queryClient.cancelQueries({ queryKey: SNAPSHOT_QUERY_ROOT });
      if (snapshotSeqRef.current !== seq) return;

      setLoadingData(true);
      try {
        const status = (await fetchSingleSlice("status", api, {
          rethrowAll: true,
        })) as AdminStatus | null;
        if (!status || snapshotSeqRef.current !== seq) return;

        if (
          activeInstanceIdRef.current !== null &&
          activeInstanceIdRef.current !== status.instance_id
        ) {
          for (const slice of ALL_SNAPSHOT_SLICES) {
            if (slice !== "status") {
              queryClient.removeQueries({ queryKey: sliceQueryKey(slice) });
            }
          }
          queryClient.removeQueries({ queryKey: SCORECARD_QUERY_ROOT });
          queryClient.removeQueries({ queryKey: READINESS_QUERY_ROOT });
          queryClient.removeQueries({ queryKey: SIGNALS_QUERY_ROOT });
          queryClient.removeQueries({ queryKey: APPROVALS_QUERY_ROOT });
          setDigestAcknowledged(false);
          setPulseEvents([]);
          callbacks.onInstanceChanged();
        }
        activeInstanceIdRef.current = status.instance_id;

        if (status.agent_count === 0) {
          for (const slice of NON_DAY0_SLICES) {
            queryClient.removeQueries({ queryKey: sliceQueryKey(slice) });
          }
          await Promise.all(DAY0_SLICES.map((slice) => fetchSingleSlice(slice, api)));
          if (snapshotSeqRef.current !== seq) return;

          const overview = queryClient.getQueryData<AdminOverview>(sliceQueryKey("overview"));
          callbacks.onCompanyMetadata(
            api.baseUrl,
            overview?.company_name || status.instance_id,
            status.instance_id,
          );
          if (countQueryCacheErrors(queryClient) === 0) {
            setLastSyncedAt(Date.now());
          }
          return;
        }

        await Promise.all(FULL_COMPANY_SLICES.map((slice) => fetchSingleSlice(slice, api)));
        if (snapshotSeqRef.current !== seq) return;

        void queryClient.invalidateQueries({ queryKey: SCORECARD_QUERY_ROOT });
        void queryClient.invalidateQueries({ queryKey: READINESS_QUERY_ROOT });
        void queryClient.invalidateQueries({ queryKey: SIGNALS_QUERY_ROOT });
        void queryClient.invalidateQueries({ queryKey: APPROVALS_QUERY_ROOT });

        const overviewRes = queryClient.getQueryData<AdminOverview>(sliceQueryKey("overview"));
        callbacks.onCompanyMetadata(
          api.baseUrl,
          overviewRes?.company_name || status.instance_id,
          status.instance_id,
        );
        void notifyDesktopWatchTarget(
          api.baseUrl,
          status.instance_id,
          overviewRes?.company_name || status.instance_id,
        );
        if (overviewRes) {
          void reportDesktopOverview(overviewRes);
        }

        if (countQueryCacheErrors(queryClient) === 0) {
          setLastSyncedAt(Date.now());
        }
      } catch (err) {
        if (isCancelledQueryError(err)) return;
        throw err;
      } finally {
        if (snapshotSeqRef.current === seq) {
          setLoadingData(false);
        }
      }
    },
    [fetchSingleSlice, queryClient],
  );

  const refreshTopics = useCallback(
    async (
      api: SourdoughAdminClient,
      topics: Set<string>,
      callbacks: SnapshotSyncCallbacks,
    ) => {
      if (topics.has("sse.replay_gap")) {
        await fetchSnapshot(api, callbacks);
        return;
      }

      activeApiRef.current = api;
      const snapSeqAtStart = snapshotSeqRef.current;
      const targetSlices = slicesForSseTopics(topics);

      const topicList = Array.from(topics);
      if (
        topicList.some(
          (t) => t.startsWith("shift.") || t.startsWith("work.") || t.startsWith("company.published"),
        )
      ) {
        void queryClient.invalidateQueries({ queryKey: SCORECARD_QUERY_ROOT });
      }
      if (
        topicList.some(
          (t) =>
            t.startsWith("readiness.") ||
            t.startsWith("signal.") ||
            t.startsWith("shift.") ||
            t.startsWith("work.") ||
            t.startsWith("outbox.") ||
            t.startsWith("ledger.") ||
            t.startsWith("company.") ||
            t.startsWith("config.") ||
            t.startsWith("policy.") ||
            t.startsWith("connector.") ||
            t.startsWith("agent.") ||
            t.startsWith("timer."),
        )
      ) {
        void queryClient.invalidateQueries({ queryKey: READINESS_QUERY_ROOT });
      }
      if (
        topicList.some(
          (t) =>
            t.startsWith("signal.") ||
            t.startsWith("shift.") ||
            t.startsWith("company.health_alert") ||
            t.startsWith("connector.") ||
            t.startsWith("outbox."),
        )
      ) {
        void queryClient.invalidateQueries({ queryKey: SIGNALS_QUERY_ROOT });
      }
      if (
        topicList.some(
          (t) =>
            t.startsWith("approval.") ||
            t.startsWith("policy.") ||
            t.startsWith("work.") ||
            t.startsWith("connector.") ||
            t.startsWith("board."),
        )
      ) {
        void queryClient.invalidateQueries({ queryKey: APPROVALS_QUERY_ROOT });
      }

      // Per-slice invalidation & fetch: disjoint topics run independently without aborting
      // unrelated in-flight slices, while repeated hits on an active slice schedule one trailing pass.
      const runSlice = async (slice: SnapshotSliceId): Promise<void> => {
        const activePromise = inFlightSlicesRef.current.get(slice);
        if (activePromise) {
          sliceDirtyWhileFetchingRef.current.add(slice);
          await activePromise.catch((err) => {
            if (err instanceof AdminApiError && err.status === 401) throw err;
          });
          if (
            snapshotSeqRef.current === snapSeqAtStart &&
            sliceDirtyWhileFetchingRef.current.has(slice)
          ) {
            sliceDirtyWhileFetchingRef.current.delete(slice);
            await fetchSingleSlice(slice, api);
          }
          return;
        }
        await fetchSingleSlice(slice, api);
      };

      await Promise.all(targetSlices.map((slice) => runSlice(slice)));
      if (snapshotSeqRef.current !== snapSeqAtStart) return;

      if (countQueryCacheErrors(queryClient) === 0) {
        setLastSyncedAt(Date.now());
      }
    },
    [fetchSingleSlice, fetchSnapshot, queryClient],
  );

  const loadMoreWork = useCallback(
    async (client: SourdoughAdminClient | null) => {
      const key = sliceQueryKey("work");
      const current = queryClient.getQueryData<PaginatedWorkSlice>(key);
      if (!client || !current?.nextCursor) return;
      const snapSeq = snapshotSeqRef.current;
      const updatedAt = queryClient.getQueryState(key)?.dataUpdatedAt ?? 0;
      const res = await client.callAction<{ items?: WorkItem[]; next_cursor?: string | null }>(
        "work.list",
        { concise: false, limit: 60, cursor: current.nextCursor },
      );
      if (
        snapshotSeqRef.current !== snapSeq ||
        (queryClient.getQueryState(key)?.dataUpdatedAt ?? 0) !== updatedAt
      ) {
        return;
      }
      queryClient.setQueryData<PaginatedWorkSlice>(key, (prev) => ({
        items: [...(prev?.items ?? []), ...(res.items ?? [])],
        nextCursor: res.next_cursor ?? null,
      }));
    },
    [queryClient],
  );

  const loadMoreShifts = useCallback(
    async (client: SourdoughAdminClient | null) => {
      const key = sliceQueryKey("shifts");
      const current = queryClient.getQueryData<PaginatedShiftsSlice>(key);
      if (!client || !current?.nextCursor) return;
      const snapSeq = snapshotSeqRef.current;
      const updatedAt = queryClient.getQueryState(key)?.dataUpdatedAt ?? 0;
      const res = await client.listShifts(undefined, 40, { cursor: current.nextCursor });
      if (
        snapshotSeqRef.current !== snapSeq ||
        (queryClient.getQueryState(key)?.dataUpdatedAt ?? 0) !== updatedAt
      ) {
        return;
      }
      queryClient.setQueryData<PaginatedShiftsSlice>(key, (prev) => ({
        shifts: [...(prev?.shifts ?? []), ...(res.shifts ?? [])],
        nextCursor: res.next_cursor ?? null,
      }));
    },
    [queryClient],
  );

  const loadMoreBriefings = useCallback(
    async (client: SourdoughAdminClient | null) => {
      const key = sliceQueryKey("briefings");
      const current = queryClient.getQueryData<PaginatedBriefingsSlice>(key);
      if (!client || !current?.nextCursor) return;
      const snapSeq = snapshotSeqRef.current;
      const updatedAt = queryClient.getQueryState(key)?.dataUpdatedAt ?? 0;
      const res = await client.listBriefings({ limit: 25, cursor: current.nextCursor });
      if (
        snapshotSeqRef.current !== snapSeq ||
        (queryClient.getQueryState(key)?.dataUpdatedAt ?? 0) !== updatedAt
      ) {
        return;
      }
      queryClient.setQueryData<PaginatedBriefingsSlice>(key, (prev) => ({
        briefings: [...(prev?.briefings ?? []), ...(res.briefings ?? [])],
        nextCursor: res.next_cursor ?? null,
      }));
    },
    [queryClient],
  );

  const loadMoreAudit = useCallback(
    async (client: SourdoughAdminClient | null) => {
      const key = sliceQueryKey("audit");
      const current = queryClient.getQueryData<PaginatedAuditSlice>(key);
      if (!client || !current?.nextCursor) return;
      const snapSeq = snapshotSeqRef.current;
      const updatedAt = queryClient.getQueryState(key)?.dataUpdatedAt ?? 0;
      const res = await client.callAction<{
        entries?: AuditEntryItem[];
        next_cursor?: string | null;
      }>("audit.list", { limit: 60, cursor: current.nextCursor });
      if (
        snapshotSeqRef.current !== snapSeq ||
        (queryClient.getQueryState(key)?.dataUpdatedAt ?? 0) !== updatedAt
      ) {
        return;
      }
      queryClient.setQueryData<PaginatedAuditSlice>(key, (prev) => ({
        entries: [...(prev?.entries ?? []), ...(res.entries ?? [])],
        nextCursor: res.next_cursor ?? null,
      }));
    },
    [queryClient],
  );

  const sliceIndex = (slice: SnapshotSliceId) => ALL_SNAPSHOT_SLICES.indexOf(slice);
  const readSlice = <T,>(slice: SnapshotSliceId): T | undefined =>
    sliceResults[sliceIndex(slice)]?.data as T | undefined;

  const briefingsSlice = readSlice<PaginatedBriefingsSlice>("briefings");
  const workSlice = readSlice<PaginatedWorkSlice>("work");
  const shiftsSlice = readSlice<PaginatedShiftsSlice>("shifts");
  const txSlice = readSlice<PaginatedTransactionsSlice>("transactions");
  const catalogSlice = readSlice<CatalogSlice>("catalog");
  const auditSlice = readSlice<PaginatedAuditSlice>("audit");

  const data = useMemo<CompanyDataState>(
    () => ({
      status: readSlice<AdminStatus>("status") ?? null,
      overview: readSlice<AdminOverview>("overview") ?? null,
      digest: readSlice<BoardDigest>("digest") ?? null,
      agents: readSlice<AgentItem[]>("agents") ?? [],
      briefings: briefingsSlice?.briefings ?? [],
      briefingsNextCursor: briefingsSlice?.nextCursor ?? null,
      workItems: workSlice?.items ?? [],
      workNextCursor: workSlice?.nextCursor ?? null,
      shifts: shiftsSlice?.shifts ?? [],
      shiftsNextCursor: shiftsSlice?.nextCursor ?? null,
      inboxItems: readSlice<InboxItem[]>("inbox") ?? [],
      policies: readSlice<PolicyItem[]>("policies") ?? [],
      policyBindings: readSlice<PolicyBindingItem[]>("policyBindings") ?? [],
      timers: readSlice<TimerItem[]>("timers") ?? [],
      accounts: readSlice<LedgerAccountItem[]>("accounts") ?? [],
      transactions: txSlice?.transactions ?? [],
      txNextCursor: txSlice?.nextCursor ?? null,
      trialBalance: readSlice<TrialBalanceReport>("trialBalance") ?? null,
      incomeStatement: readSlice<IncomeStatementReport>("incomeStatement") ?? null,
      usageSummary: readSlice<UsageSummary>("usageSummary") ?? null,
      usageRecords: readSlice<UsageRecordItem[]>("usageRecords") ?? [],
      connectors: readSlice<ConnectorItem[]>("connectors") ?? [],
      catalog: catalogSlice?.adapters ?? [],
      catalogPresets: catalogSlice?.presets ?? [],
      outbox: readSlice<OutboxItem[]>("outbox") ?? [],
      auditEntries: auditSlice?.entries ?? [],
      auditNextCursor: auditSlice?.nextCursor ?? null,
      configSnapshot: readSlice<ConfigSnapshot>("config") ?? null,
      repoFiles: readSlice<RepoFileEntry[]>("repoFiles") ?? [],
      repoWidgets: readSlice<LoadedRepoWidget[]>("appViews") ?? [],
      repoCommits: readSlice<RepoCommitItem[]>("repoCommits") ?? [],
      repoBranches: readSlice<RepoBranchItem[]>("repoBranches") ?? [],
      pulseEvents,
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [sliceResults, pulseEvents],
  );

  const syncError = useMemo(
    () =>
      formatSliceSyncError(
        ALL_SNAPSHOT_SLICES.map((slice, idx) => ({
          slice,
          error: sliceResults[idx]?.error ?? null,
        })),
      ),
    [sliceResults],
  );

  const value = useMemo<SnapshotContextValue>(
    () => ({
      data,
      loadingData,
      lastSyncedAt,
      digestAcknowledged,
      syncError,
      activeInstanceIdRef,
      fetchSnapshot,
      refreshTopics,
      acknowledgeDigest,
      loadMoreWork,
      loadMoreShifts,
      loadMoreBriefings,
      loadMoreAudit,
      appendPulseEvent,
      resetSnapshot,
      invalidatePendingFetches,
    }),
    [
      data,
      loadingData,
      lastSyncedAt,
      digestAcknowledged,
      syncError,
      fetchSnapshot,
      refreshTopics,
      acknowledgeDigest,
      loadMoreWork,
      loadMoreShifts,
      loadMoreBriefings,
      loadMoreAudit,
      appendPulseEvent,
      resetSnapshot,
      invalidatePendingFetches,
    ],
  );

  return <SnapshotContext.Provider value={value}>{children}</SnapshotContext.Provider>;
}

export function SnapshotProvider({ children }: { children: ReactNode }) {
  const existingClient = useContext(QueryClientContext);
  const [fallbackClient] = useState<QueryClient | null>(() =>
    existingClient ? null : createSourdoughQueryClient(),
  );

  if (existingClient) {
    return <SnapshotProviderInner>{children}</SnapshotProviderInner>;
  }
  return (
    <QueryClientProvider client={fallbackClient!}>
      <SnapshotProviderInner>{children}</SnapshotProviderInner>
    </QueryClientProvider>
  );
}

export function useCompanySnapshot(): SnapshotContextValue {
  const ctx = useContext(SnapshotContext);
  if (!ctx) throw new Error("useCompanySnapshot must be used inside SnapshotProvider.");
  return ctx;
}
