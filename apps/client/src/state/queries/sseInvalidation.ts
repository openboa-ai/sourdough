import type { QueryClient } from "@tanstack/react-query";
import {
  ALL_SNAPSHOT_SLICES,
  APPROVALS_QUERY_ROOT,
  COMPANY_WIDGET_QUERY_ROOT,
  CONNECTOR_VIEW_QUERY_ROOT,
  DESK_FILE_QUERY_ROOT,
  DIFF_REVIEW_QUERY_ROOT,
  READINESS_QUERY_ROOT,
  REPO_DETAIL_QUERY_ROOT,
  SCORECARD_QUERY_ROOT,
  SHIFT_TRACE_QUERY_ROOT,
  SHIFT_TRANSCRIPT_QUERY_ROOT,
  SIGNALS_QUERY_ROOT,
  SOURDOUGH_QUERY_ROOT,
  sliceQueryKey,
  WORK_DETAIL_QUERY_ROOT,
} from "../queryKeys";

const SECONDARY_QUERY_ROOTS = [
  SCORECARD_QUERY_ROOT,
  READINESS_QUERY_ROOT,
  SIGNALS_QUERY_ROOT,
  APPROVALS_QUERY_ROOT,
  REPO_DETAIL_QUERY_ROOT,
  CONNECTOR_VIEW_QUERY_ROOT,
  COMPANY_WIDGET_QUERY_ROOT,
  SHIFT_TRANSCRIPT_QUERY_ROOT,
  SHIFT_TRACE_QUERY_ROOT,
  DIFF_REVIEW_QUERY_ROOT,
  WORK_DETAIL_QUERY_ROOT,
  DESK_FILE_QUERY_ROOT,
] as const;

const SCORECARD_TOPIC_PREFIXES = ["shift.", "work.", "company.published"] as const;

const READINESS_TOPIC_PREFIXES = [
  "readiness.",
  "signal.",
  "shift.",
  "work.",
  "outbox.",
  "ledger.",
  "company.",
  "config.",
  "policy.",
  "connector.",
  "agent.",
  "timer.",
] as const;

const SIGNALS_TOPIC_PREFIXES = [
  "signal.",
  "shift.",
  "company.health_alert",
  "connector.",
  "outbox.",
] as const;

const APPROVALS_TOPIC_PREFIXES = ["approval.", "policy.", "work.", "connector.", "board."] as const;

const REPO_DETAIL_TOPIC_PREFIXES = [
  "company.published",
  "company.charter_updated",
  "agent.sync_conflict",
  "work.",
] as const;

const CONNECTOR_VIEW_TOPIC_PREFIXES = ["connector.", "outbox."] as const;

const COMPANY_WIDGET_TOPIC_PREFIXES = [
  "company.published",
  "agent.sync_conflict",
  "connector.",
] as const;

const SHIFT_TRANSCRIPT_TOPIC_PREFIXES = ["shift."] as const;

const DIFF_REVIEW_TOPIC_PREFIXES = ["work.", "company.published", "agent.sync_conflict"] as const;

const WORK_DETAIL_TOPIC_PREFIXES = ["work.", "board.", "company.published"] as const;

const DESK_FILE_TOPIC_PREFIXES = ["company.published", "agent.sync_conflict"] as const;

const TOPIC_INVALIDATION_RULES = [
  { root: SCORECARD_QUERY_ROOT, prefixes: SCORECARD_TOPIC_PREFIXES },
  { root: READINESS_QUERY_ROOT, prefixes: READINESS_TOPIC_PREFIXES },
  { root: SIGNALS_QUERY_ROOT, prefixes: SIGNALS_TOPIC_PREFIXES },
  { root: APPROVALS_QUERY_ROOT, prefixes: APPROVALS_TOPIC_PREFIXES },
  { root: REPO_DETAIL_QUERY_ROOT, prefixes: REPO_DETAIL_TOPIC_PREFIXES },
  { root: CONNECTOR_VIEW_QUERY_ROOT, prefixes: CONNECTOR_VIEW_TOPIC_PREFIXES },
  { root: COMPANY_WIDGET_QUERY_ROOT, prefixes: COMPANY_WIDGET_TOPIC_PREFIXES },
  { root: SHIFT_TRANSCRIPT_QUERY_ROOT, prefixes: SHIFT_TRANSCRIPT_TOPIC_PREFIXES },
  { root: SHIFT_TRACE_QUERY_ROOT, prefixes: SHIFT_TRANSCRIPT_TOPIC_PREFIXES },
  { root: DIFF_REVIEW_QUERY_ROOT, prefixes: DIFF_REVIEW_TOPIC_PREFIXES },
  { root: WORK_DETAIL_QUERY_ROOT, prefixes: WORK_DETAIL_TOPIC_PREFIXES },
  { root: DESK_FILE_QUERY_ROOT, prefixes: DESK_FILE_TOPIC_PREFIXES },
] as const;

function matchesAnyPrefix(topics: readonly string[], prefixes: readonly string[]): boolean {
  return topics.some((topic) => prefixes.some((prefix) => topic.startsWith(prefix)));
}

/**
 * Invalidate only the secondary TanStack Query roots impacted by a batch of SSE topics.
 * Leaves unrelated domains (such as ledger or audit) untouched in QueryCache.
 */
export function invalidateSecondaryQueriesForTopics(
  queryClient: QueryClient,
  topics: Iterable<string>,
): void {
  const topicList = Array.from(topics);
  for (const rule of TOPIC_INVALIDATION_RULES) {
    if (matchesAnyPrefix(topicList, rule.prefixes)) {
      void queryClient.invalidateQueries({ queryKey: rule.root });
    }
  }
}

export function invalidateAllSecondaryQueries(queryClient: QueryClient): void {
  for (const root of SECONDARY_QUERY_ROOTS) {
    void queryClient.invalidateQueries({ queryKey: root });
  }
}

export function cancelAllManagedQueries(queryClient: QueryClient): void {
  void queryClient.cancelQueries({ queryKey: SOURDOUGH_QUERY_ROOT });
}

export function removeAllManagedQueries(queryClient: QueryClient): void {
  queryClient.removeQueries({ queryKey: SOURDOUGH_QUERY_ROOT });
}

export function removeSecondaryQueries(queryClient: QueryClient): void {
  queryClient.removeQueries({
    queryKey: SOURDOUGH_QUERY_ROOT,
    predicate: (query) => query.queryKey[1] !== "snapshot",
  });
}

export function removeNonStatusSnapshotQueries(queryClient: QueryClient): void {
  for (const slice of ALL_SNAPSHOT_SLICES) {
    if (slice !== "status") {
      queryClient.removeQueries({ queryKey: sliceQueryKey(slice) });
    }
  }
}
