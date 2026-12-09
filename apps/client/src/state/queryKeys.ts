import {
  hashKey,
  notifyManager,
  QueryClient,
  type QueryKey,
  useQueryClient,
} from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";

let schedulerConfigured = false;

export const SOURDOUGH_QUERY_ROOT = ["sourdough"] as const;
export const SNAPSHOT_QUERY_ROOT = ["sourdough", "snapshot"] as const;
export const SCORECARD_QUERY_ROOT = ["sourdough", "scorecard"] as const;
export const READINESS_QUERY_ROOT = ["sourdough", "readiness"] as const;
export const SIGNALS_QUERY_ROOT = ["sourdough", "signals"] as const;
export const APPROVALS_QUERY_ROOT = ["sourdough", "approvals"] as const;
export const REPO_DETAIL_QUERY_ROOT = ["sourdough", "repo"] as const;
export const CONNECTOR_VIEW_QUERY_ROOT = ["sourdough", "connector_view"] as const;
export const COMPANY_WIDGET_QUERY_ROOT = ["sourdough", "company_widget"] as const;
export const SHIFT_TRANSCRIPT_QUERY_ROOT = ["sourdough", "shift-transcript"] as const;
export const SHIFT_TRACE_QUERY_ROOT = ["sourdough", "shiftTrace"] as const;
export const DIFF_REVIEW_QUERY_ROOT = ["sourdough", "diffReview"] as const;
export const WORK_DETAIL_QUERY_ROOT = ["sourdough", "work-detail"] as const;
export const DESK_FILE_QUERY_ROOT = ["sourdough", "desk-file"] as const;

export type SnapshotSliceId =
  | "status"
  | "overview"
  | "digest"
  | "agents"
  | "briefings"
  | "work"
  | "shifts"
  | "inbox"
  | "policies"
  | "policyBindings"
  | "timers"
  | "accounts"
  | "transactions"
  | "trialBalance"
  | "incomeStatement"
  | "usageSummary"
  | "usageRecords"
  | "connectors"
  | "catalog"
  | "outbox"
  | "audit"
  | "config"
  | "repoFiles"
  | "repoCommits"
  | "repoBranches"
  | "appViews";

export const ALL_SNAPSHOT_SLICES: readonly SnapshotSliceId[] = [
  "status",
  "overview",
  "digest",
  "agents",
  "briefings",
  "work",
  "shifts",
  "inbox",
  "policies",
  "policyBindings",
  "timers",
  "accounts",
  "transactions",
  "trialBalance",
  "incomeStatement",
  "usageSummary",
  "usageRecords",
  "connectors",
  "catalog",
  "outbox",
  "audit",
  "config",
  "repoFiles",
  "repoCommits",
  "repoBranches",
  "appViews",
];

export const SLICE_LABELS: Record<SnapshotSliceId, string> = {
  status: "company snapshot",
  overview: "overview",
  digest: "digest",
  agents: "agents",
  briefings: "briefings",
  work: "work",
  shifts: "shifts",
  inbox: "inbox",
  policies: "policies",
  policyBindings: "policy bindings",
  timers: "timers",
  accounts: "accounts",
  transactions: "transactions",
  trialBalance: "trial balance",
  incomeStatement: "income statement",
  usageSummary: "usage summary",
  usageRecords: "usage records",
  connectors: "connectors",
  catalog: "connector catalog",
  outbox: "outbox",
  audit: "audit log",
  config: "config",
  repoFiles: "repository files",
  repoCommits: "repository log",
  repoBranches: "repository branches",
  appViews: "company views",
};

export function sliceQueryKey(slice: SnapshotSliceId) {
  return [...SNAPSHOT_QUERY_ROOT, slice] as const;
}

export function scorecardQueryKey(agentId?: string, windowDays = 7) {
  if (agentId) {
    return [...SCORECARD_QUERY_ROOT, "agent", agentId, windowDays] as const;
  }
  return [...SCORECARD_QUERY_ROOT, "company", windowDays] as const;
}

export function readinessQueryKey(persistReport = false) {
  return [...READINESS_QUERY_ROOT, persistReport ? "persist" : "live"] as const;
}

export function signalsQueryKey(params?: {
  status?: string;
  category?: string;
  severity?: string;
}) {
  return [
    ...SIGNALS_QUERY_ROOT,
    params?.status ?? "all",
    params?.category ?? "all",
    params?.severity ?? "all",
  ] as const;
}

export function approvalsQueryKey(status?: string) {
  return [...APPROVALS_QUERY_ROOT, status ?? "all"] as const;
}

/**
 * Passively subscribe to cached TanStack Query data for a key without triggering fetches
 * or registering an observer without a queryFn.
 */
export function useCachedQueryData<T>(queryKey: QueryKey): T | undefined {
  const queryClient = useQueryClient();
  const keyHash = hashKey(queryKey);
  const cache = queryClient.getQueryCache();
  const subscribe = useCallback(
    (onStoreChange: () => void) =>
      cache.subscribe((event) => {
        if (event.query.queryHash === keyHash) {
          onStoreChange();
        }
      }),
    [cache, keyHash],
  );
  return useSyncExternalStore(
    subscribe,
    () => queryClient.getQueryData<T>(queryKey),
    () => undefined,
  );
}

export function createSourdoughQueryClient(): QueryClient {
  if (!schedulerConfigured && typeof queueMicrotask === "function") {
    notifyManager.setScheduler(queueMicrotask);
    schedulerConfigured = true;
  }
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        refetchOnWindowFocus: false,
        refetchOnReconnect: false,
        staleTime: Infinity,
      },
    },
  });
}

/**
 * Pure deterministic SSE topic-to-TanStack-Query slice mapping.
 * Ensures narrow SSE updates invalidate ONLY affected query keys without refetch storms.
 */
export function slicesForSseTopics(topics: Iterable<string>): SnapshotSliceId[] {
  const topicList = Array.from(topics);
  const slices = new Set<SnapshotSliceId>(["overview", "digest"]);

  const hasPrefix = (prefixes: string[]) =>
    topicList.some((t) => prefixes.some((p) => t.startsWith(p)));

  if (hasPrefix(["company.paused", "company.resumed"])) {
    slices.add("status");
  }
  if (
    hasPrefix([
      "shift.",
      "board.steer",
      "agent.sync_conflict",
      "agent.consolidation_flagged",
      "company.health_alert",
    ])
  ) {
    slices.add("shifts");
    slices.add("inbox");
    slices.add("usageRecords");
    slices.add("usageSummary");
  }
  if (hasPrefix(["work.", "company.published"])) {
    slices.add("work");
  }
  if (
    hasPrefix([
      "work.",
      "company.published",
      "agent.sync_conflict",
      "agent.consolidation_flagged",
      "company.health_alert",
    ])
  ) {
    slices.add("repoBranches");
  }
  if (hasPrefix(["company.published", "agent.sync_conflict", "company.charter_updated"])) {
    slices.add("repoFiles");
    slices.add("repoCommits");
    if (hasPrefix(["company.published", "agent.sync_conflict"])) {
      slices.add("appViews");
    }
  }
  if (hasPrefix(["work.", "board."])) {
    slices.add("briefings");
  }
  if (hasPrefix(["agent.", "policy."])) {
    slices.add("agents");
    slices.add("policies");
    slices.add("policyBindings");
  }
  if (hasPrefix(["timer."])) {
    slices.add("timers");
  }
  if (hasPrefix(["config."])) {
    slices.add("config");
  }
  if (hasPrefix(["ledger."])) {
    slices.add("accounts");
    slices.add("transactions");
    slices.add("trialBalance");
    slices.add("incomeStatement");
  }
  if (hasPrefix(["connector.", "outbox."])) {
    slices.add("connectors");
    slices.add("outbox");
  }

  return Array.from(slices);
}
