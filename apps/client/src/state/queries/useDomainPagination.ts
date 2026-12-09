import type { QueryClient } from "@tanstack/react-query";
import { type RefObject, useCallback } from "react";
import type { SourdoughAdminClient } from "../../api/client";
import type { AuditEntryItem, WorkItem } from "../../api/types";
import { type SnapshotSliceId, sliceQueryKey } from "../queryKeys";
import type { SnapshotSliceDataMap } from "./types";

interface PaginatedFetchConfig<K extends SnapshotSliceId, TRes> {
  queryClient: QueryClient;
  snapshotSeqRef: RefObject<number>;
  slice: K;
  getCursor: (current: SnapshotSliceDataMap[K] | undefined) => string | null | undefined;
  fetchPage: (cursor: string) => Promise<TRes>;
  mergePage: (prev: SnapshotSliceDataMap[K] | undefined, res: TRes) => SnapshotSliceDataMap[K];
}

async function loadNextPage<K extends SnapshotSliceId, TRes>(
  config: PaginatedFetchConfig<K, TRes>,
): Promise<void> {
  const { queryClient, snapshotSeqRef, slice, getCursor, fetchPage, mergePage } = config;
  const key = sliceQueryKey(slice);
  const current = queryClient.getQueryData<SnapshotSliceDataMap[K]>(key);
  const cursor = getCursor(current);
  if (!cursor) return;

  const snapSeq = snapshotSeqRef.current;
  const updatedAt = queryClient.getQueryState(key)?.dataUpdatedAt ?? 0;
  const res = await fetchPage(cursor);
  const latestUpdatedAt = queryClient.getQueryState(key)?.dataUpdatedAt ?? 0;
  if (snapshotSeqRef.current !== snapSeq || latestUpdatedAt !== updatedAt) {
    return;
  }
  queryClient.setQueryData<SnapshotSliceDataMap[K]>(key, (prev) => mergePage(prev, res));
}

export interface DomainPaginationActions {
  loadMoreWork: (client: SourdoughAdminClient | null) => Promise<void>;
  loadMoreShifts: (client: SourdoughAdminClient | null) => Promise<void>;
  loadMoreBriefings: (client: SourdoughAdminClient | null) => Promise<void>;
  loadMoreAudit: (client: SourdoughAdminClient | null) => Promise<void>;
}

export function useDomainPagination(
  queryClient: QueryClient,
  snapshotSeqRef: RefObject<number>,
): DomainPaginationActions {
  const loadMoreWork = useCallback(
    async (client: SourdoughAdminClient | null) => {
      if (!client) return;
      await loadNextPage({
        queryClient,
        snapshotSeqRef,
        slice: "work",
        getCursor: (current) => current?.nextCursor,
        fetchPage: (cursor) =>
          client.callAction<{ items?: WorkItem[]; next_cursor?: string | null }>("work.list", {
            concise: false,
            limit: 60,
            cursor,
          }),
        mergePage: (prev, res) => ({
          items: [...(prev?.items ?? []), ...(res.items ?? [])],
          nextCursor: res.next_cursor ?? null,
        }),
      });
    },
    [queryClient, snapshotSeqRef],
  );

  const loadMoreShifts = useCallback(
    async (client: SourdoughAdminClient | null) => {
      if (!client) return;
      await loadNextPage({
        queryClient,
        snapshotSeqRef,
        slice: "shifts",
        getCursor: (current) => current?.nextCursor,
        fetchPage: (cursor) => client.listShifts(undefined, 40, { cursor }),
        mergePage: (prev, res) => ({
          shifts: [...(prev?.shifts ?? []), ...(res.shifts ?? [])],
          nextCursor: res.next_cursor ?? null,
        }),
      });
    },
    [queryClient, snapshotSeqRef],
  );

  const loadMoreBriefings = useCallback(
    async (client: SourdoughAdminClient | null) => {
      if (!client) return;
      await loadNextPage({
        queryClient,
        snapshotSeqRef,
        slice: "briefings",
        getCursor: (current) => current?.nextCursor,
        fetchPage: (cursor) => client.listBriefings({ limit: 25, cursor }),
        mergePage: (prev, res) => ({
          briefings: [...(prev?.briefings ?? []), ...(res.briefings ?? [])],
          nextCursor: res.next_cursor ?? null,
        }),
      });
    },
    [queryClient, snapshotSeqRef],
  );

  const loadMoreAudit = useCallback(
    async (client: SourdoughAdminClient | null) => {
      if (!client) return;
      await loadNextPage({
        queryClient,
        snapshotSeqRef,
        slice: "audit",
        getCursor: (current) => current?.nextCursor,
        fetchPage: (cursor) =>
          client.callAction<{ entries?: AuditEntryItem[]; next_cursor?: string | null }>(
            "audit.list",
            { limit: 60, cursor },
          ),
        mergePage: (prev, res) => ({
          entries: [...(prev?.entries ?? []), ...(res.entries ?? [])],
          nextCursor: res.next_cursor ?? null,
        }),
      });
    },
    [queryClient, snapshotSeqRef],
  );

  return { loadMoreWork, loadMoreShifts, loadMoreBriefings, loadMoreAudit };
}
