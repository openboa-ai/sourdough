import {
  type QueryClient,
  QueryClientContext,
  QueryClientProvider,
  useQueryClient,
} from "@tanstack/react-query";
import {
  createContext,
  type ReactNode,
  type RefObject,
  useCallback,
  useContext,
  useMemo,
  useRef,
  useState,
} from "react";
import { AdminApiError, type SourdoughAdminClient } from "../api/client";
import { notifyDesktopWatchTarget, reportDesktopOverview } from "../api/desktopBridge";
import type { AdminOverview, AdminStatus, SsePulseEvent } from "../api/types";
import {
  approveWorkProposal,
  countQueryCacheErrors,
  fetchSliceData,
  formatSliceSyncError,
  isCancelledQueryError,
  shouldRethrowSliceError,
} from "./queries/fetchers";
import {
  cancelAllManagedQueries,
  invalidateAllSecondaryQueries,
  invalidateSecondaryQueriesForTopics,
  removeAllManagedQueries,
  removeNonStatusSnapshotQueries,
  removeSecondaryQueries,
} from "./queries/sseInvalidation";
import {
  type CompanyDataState,
  DAY0_SLICES,
  FULL_COMPANY_SLICES,
  NON_DAY0_SLICES,
  type SnapshotSliceDataMap,
  type SnapshotSyncCallbacks,
} from "./queries/types";
import { useDomainPagination } from "./queries/useDomainPagination";
import {
  useCoreDomainQueries,
  useEcosystemDomainQueries,
  useExecutionDomainQueries,
  useFinanceDomainQueries,
  useGovernanceDomainQueries,
} from "./queries/useSnapshotDomains";
import {
  createSourdoughQueryClient,
  SNAPSHOT_QUERY_ROOT,
  type SnapshotSliceId,
  sliceQueryKey,
  slicesForSseTopics,
} from "./queryKeys";

export type { CompanyDataState, SnapshotSyncCallbacks };
export { approveWorkProposal };

async function executeSingleSliceFetch<K extends SnapshotSliceId>(
  queryClient: QueryClient,
  slice: K,
  api: SourdoughAdminClient,
  opts?: { rethrowAll?: boolean },
): Promise<SnapshotSliceDataMap[K] | null> {
  const queryKey = sliceQueryKey(slice);
  await queryClient.invalidateQueries({ queryKey, refetchType: "none" });
  try {
    return await queryClient.fetchQuery({
      queryKey,
      queryFn: ({ signal }) => fetchSliceData(slice, api, signal),
      staleTime: 0,
    });
  } catch (err) {
    if (shouldRethrowSliceError(err, opts?.rethrowAll)) {
      throw err;
    }
    return null;
  }
}

interface SnapshotContextValue {
  data: CompanyDataState;
  loadingData: boolean;
  lastSyncedAt: number | null;
  digestAcknowledged: boolean;
  syncError: string | null;
  activeInstanceIdRef: RefObject<string | null>;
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

  const core = useCoreDomainQueries(activeApiRef);
  const execution = useExecutionDomainQueries(activeApiRef);
  const governance = useGovernanceDomainQueries(activeApiRef);
  const finance = useFinanceDomainQueries(activeApiRef);
  const ecosystem = useEcosystemDomainQueries(activeApiRef);

  const { loadMoreWork, loadMoreShifts, loadMoreBriefings, loadMoreAudit } = useDomainPagination(
    queryClient,
    snapshotSeqRef,
  );

  const invalidatePendingFetches = useCallback(() => {
    snapshotSeqRef.current += 1;
    inFlightSlicesRef.current.clear();
    sliceDirtyWhileFetchingRef.current.clear();
    cancelAllManagedQueries(queryClient);
  }, [queryClient]);

  const resetSnapshot = useCallback(() => {
    removeAllManagedQueries(queryClient);
    inFlightSlicesRef.current.clear();
    sliceDirtyWhileFetchingRef.current.clear();
    setDigestAcknowledged(false);
    setPulseEvents([]);
    setLastSyncedAt(null);
  }, [queryClient]);

  const appendPulseEvent = useCallback((ev: SsePulseEvent) => {
    setPulseEvents((prev) => [ev, ...prev.filter((p) => p.event_id !== ev.event_id)].slice(0, 60));
  }, []);

  const fetchSingleSlice = useCallback(
    async <K extends SnapshotSliceId>(
      slice: K,
      api: SourdoughAdminClient,
      opts?: { rethrowAll?: boolean },
    ): Promise<SnapshotSliceDataMap[K] | null> => {
      activeApiRef.current = api;
      const task = executeSingleSliceFetch(queryClient, slice, api, opts);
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

  const handleInstanceSwitch = useCallback(
    (status: AdminStatus, callbacks: SnapshotSyncCallbacks) => {
      if (
        activeInstanceIdRef.current !== null &&
        activeInstanceIdRef.current !== status.instance_id
      ) {
        removeNonStatusSnapshotQueries(queryClient);
        removeSecondaryQueries(queryClient);
        setDigestAcknowledged(false);
        setPulseEvents([]);
        callbacks.onInstanceChanged();
      }
      activeInstanceIdRef.current = status.instance_id;
    },
    [queryClient],
  );

  const syncDay0Snapshot = useCallback(
    async (
      api: SourdoughAdminClient,
      status: AdminStatus,
      seq: number,
      callbacks: SnapshotSyncCallbacks,
    ) => {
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
    },
    [fetchSingleSlice, queryClient],
  );

  const syncFullCompanySnapshot = useCallback(
    async (
      api: SourdoughAdminClient,
      status: AdminStatus,
      seq: number,
      callbacks: SnapshotSyncCallbacks,
    ) => {
      await Promise.all(FULL_COMPANY_SLICES.map((slice) => fetchSingleSlice(slice, api)));
      if (snapshotSeqRef.current !== seq) return;

      invalidateAllSecondaryQueries(queryClient);
      const overviewRes = queryClient.getQueryData<AdminOverview>(sliceQueryKey("overview"));
      const companyName = overviewRes?.company_name || status.instance_id;
      callbacks.onCompanyMetadata(api.baseUrl, companyName, status.instance_id);
      void notifyDesktopWatchTarget(api.baseUrl, status.instance_id, companyName);
      if (overviewRes) {
        void reportDesktopOverview(overviewRes);
      }
      if (countQueryCacheErrors(queryClient) === 0) {
        setLastSyncedAt(Date.now());
      }
    },
    [fetchSingleSlice, queryClient],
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
        const status = await fetchSingleSlice("status", api, { rethrowAll: true });
        if (!status || snapshotSeqRef.current !== seq) return;

        handleInstanceSwitch(status, callbacks);
        if (status.agent_count === 0) {
          await syncDay0Snapshot(api, status, seq, callbacks);
          return;
        }
        await syncFullCompanySnapshot(api, status, seq, callbacks);
      } catch (err) {
        if (isCancelledQueryError(err)) return;
        throw err;
      } finally {
        if (snapshotSeqRef.current === seq) {
          setLoadingData(false);
        }
      }
    },
    [
      fetchSingleSlice,
      handleInstanceSwitch,
      queryClient,
      syncDay0Snapshot,
      syncFullCompanySnapshot,
    ],
  );

  const runSliceWithCoalescing = useCallback(
    async (slice: SnapshotSliceId, api: SourdoughAdminClient, snapSeqAtStart: number) => {
      const activePromise = inFlightSlicesRef.current.get(slice);
      if (!activePromise) {
        await fetchSingleSlice(slice, api);
        return;
      }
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
    },
    [fetchSingleSlice],
  );

  const refreshTopics = useCallback(
    async (api: SourdoughAdminClient, topics: Set<string>, callbacks: SnapshotSyncCallbacks) => {
      if (topics.has("sse.replay_gap")) {
        await fetchSnapshot(api, callbacks);
        return;
      }

      activeApiRef.current = api;
      const snapSeqAtStart = snapshotSeqRef.current;
      const targetSlices = slicesForSseTopics(topics);
      invalidateSecondaryQueriesForTopics(queryClient, topics);

      // Per-slice invalidation & fetch: disjoint topics run independently without aborting
      // unrelated in-flight slices, while repeated hits on an active slice schedule one trailing pass.
      await Promise.all(
        targetSlices.map((slice) => runSliceWithCoalescing(slice, api, snapSeqAtStart)),
      );
      if (snapshotSeqRef.current !== snapSeqAtStart) return;

      if (countQueryCacheErrors(queryClient) === 0) {
        setLastSyncedAt(Date.now());
      }
    },
    [fetchSnapshot, queryClient, runSliceWithCoalescing],
  );

  const data = useMemo<CompanyDataState>(
    () => ({
      ...core.data,
      ...execution.data,
      ...governance.data,
      ...finance.data,
      ...ecosystem.data,
      pulseEvents,
    }),
    [core.data, execution.data, governance.data, finance.data, ecosystem.data, pulseEvents],
  );

  const syncError = useMemo(
    () =>
      formatSliceSyncError([
        ...core.errors,
        ...execution.errors,
        ...governance.errors,
        ...finance.errors,
        ...ecosystem.errors,
      ]),
    [core.errors, execution.errors, governance.errors, finance.errors, ecosystem.errors],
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

function FallbackQueryProvider({ children }: { children: ReactNode }) {
  const [fallbackClient] = useState<QueryClient>(() => createSourdoughQueryClient());
  return (
    <QueryClientProvider client={fallbackClient}>
      <SnapshotProviderInner>{children}</SnapshotProviderInner>
    </QueryClientProvider>
  );
}

export function SnapshotProvider({ children }: { children: ReactNode }) {
  const existingClient = useContext(QueryClientContext);
  if (existingClient) {
    return <SnapshotProviderInner>{children}</SnapshotProviderInner>;
  }
  return <FallbackQueryProvider>{children}</FallbackQueryProvider>;
}

export function useCompanySnapshot(): SnapshotContextValue {
  const ctx = useContext(SnapshotContext);
  if (!ctx) throw new Error("useCompanySnapshot must be used inside SnapshotProvider.");
  return ctx;
}
