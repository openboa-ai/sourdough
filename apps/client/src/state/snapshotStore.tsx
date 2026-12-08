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

function mapAppViewSummary(view: AppViewSummary): LoadedRepoWidget {
  const blocks = Array.isArray(view.blocks) ? view.blocks : [];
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

const EMPTY_COMPANY_DATA: CompanyDataState = {
  status: null,
  overview: null,
  digest: null,
  agents: [],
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
  catalogPresets: [],
  outbox: [],
  auditEntries: [],
  auditNextCursor: null,
  configSnapshot: null,
  repoFiles: [],
  repoWidgets: [],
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

interface SubFetchTracker {
  attempted: Set<string>;
  failures: string[];
  guard: <T>(label: string, promise: Promise<T>) => Promise<T | null>;
}

function createSubFetchTracker(): SubFetchTracker {
  const attempted = new Set<string>();
  const failures: string[] = [];
  return {
    attempted,
    failures,
    guard<T>(label: string, promise: Promise<T>): Promise<T | null> {
      attempted.add(label);
      return promise.catch((err: unknown) => {
        if (err instanceof AdminApiError && err.status === 401) throw err;
        if (isAbortError(err)) throw err;
        failures.push(label);
        return null;
      });
    },
  };
}

function formatPartialSyncError(failures: string[]): string | null {
  if (!failures.length) return null;
  const sample = failures.slice(0, 3).join(", ");
  const extra = failures.length > 3 ? ` (+${failures.length - 3} more)` : "";
  return `Partial sync warning: failed to refresh ${sample}${extra}. Showing last verified data.`;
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
  refreshTopics: (api: SourdoughAdminClient, topics: Set<string>, callbacks: SnapshotSyncCallbacks) => Promise<void>;
  acknowledgeDigest: (client: SourdoughAdminClient | null, pushToast: (msg: string) => void) => Promise<void>;
  loadMoreWork: (client: SourdoughAdminClient | null) => Promise<void>;
  loadMoreShifts: (client: SourdoughAdminClient | null) => Promise<void>;
  loadMoreBriefings: (client: SourdoughAdminClient | null) => Promise<void>;
  loadMoreAudit: (client: SourdoughAdminClient | null) => Promise<void>;
  appendPulseEvent: (ev: SsePulseEvent) => void;
  resetSnapshot: () => void;
  invalidatePendingFetches: () => void;
}

const SnapshotContext = createContext<SnapshotContextValue | null>(null);

export function SnapshotProvider({ children }: { children: ReactNode }) {
  const [data, setData] = useState<CompanyDataState>(EMPTY_COMPANY_DATA);
  const [loadingData, setLoadingData] = useState(false);
  const [lastSyncedAt, setLastSyncedAt] = useState<number | null>(null);
  const [digestAcknowledged, setDigestAcknowledged] = useState(false);
  const [syncError, setSyncError] = useState<string | null>(null);

  const snapshotSeqRef = useRef(0);
  const topicSeqRef = useRef(0);
  const activeInstanceIdRef = useRef<string | null>(null);
  const snapshotAbortRef = useRef<AbortController | null>(null);
  const topicAbortRef = useRef<AbortController | null>(null);
  const queuedTopicsRef = useRef<Set<string>>(new Set());
  const queuedTargetRef = useRef<{
    api: SourdoughAdminClient;
    callbacks: SnapshotSyncCallbacks;
  } | null>(null);
  const topicDrainPromiseRef = useRef<Promise<void> | null>(null);
  const failedSlicesRef = useRef<Set<string>>(new Set());
  const sliceRevRef = useRef({ work: 0, shifts: 0, briefings: 0, audit: 0 });

  const invalidatePendingFetches = useCallback(() => {
    snapshotSeqRef.current += 1;
    topicSeqRef.current += 1;
    snapshotAbortRef.current?.abort();
    snapshotAbortRef.current = null;
    topicAbortRef.current?.abort();
    topicAbortRef.current = null;
    queuedTopicsRef.current.clear();
    queuedTargetRef.current = null;
    topicDrainPromiseRef.current = null;
  }, []);

  useEffect(() => invalidatePendingFetches, [invalidatePendingFetches]);

  const resetSnapshot = useCallback(() => {
    setData(EMPTY_COMPANY_DATA);
    setDigestAcknowledged(false);
    failedSlicesRef.current.clear();
    queuedTopicsRef.current.clear();
    queuedTargetRef.current = null;
    sliceRevRef.current = { work: 0, shifts: 0, briefings: 0, audit: 0 };
    setSyncError(null);
  }, []);

  const appendPulseEvent = useCallback((ev: SsePulseEvent) => {
    setData((prev) => ({
      ...prev,
      pulseEvents: [ev, ...prev.pulseEvents.filter((p) => p.event_id !== ev.event_id)].slice(0, 60),
    }));
  }, []);

  const acknowledgeDigest = useCallback(
    async (client: SourdoughAdminClient | null, pushToast: (msg: string) => void) => {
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
    },
    [],
  );

  const fetchSnapshot = useCallback(
    async (api: SourdoughAdminClient, callbacks: SnapshotSyncCallbacks) => {
      snapshotAbortRef.current?.abort();
      const abortCtrl = new AbortController();
      snapshotAbortRef.current = abortCtrl;
      const seq = ++snapshotSeqRef.current;
      // Supersede any older topic refresh so stale topic responses cannot clobber this full sync.
      topicSeqRef.current += 1;
      topicAbortRef.current?.abort();
      topicAbortRef.current = null;
      queuedTopicsRef.current.clear();
      queuedTargetRef.current = null;
      topicDrainPromiseRef.current = null;

      const reqOpts = { signal: abortCtrl.signal };
      setLoadingData(true);
      try {
        const status = await api.status(reqOpts);
        if (snapshotSeqRef.current !== seq || abortCtrl.signal.aborted) return;

        if (
          activeInstanceIdRef.current !== null &&
          activeInstanceIdRef.current !== status.instance_id
        ) {
          resetSnapshot();
          callbacks.onInstanceChanged();
        }
        activeInstanceIdRef.current = status.instance_id;
        setData((prev) => ({ ...prev, status }));

        if (status.agent_count === 0) {
          const tracker = createSubFetchTracker();
          const [configSnapshot, overview] = await Promise.all([
            tracker.guard("config", api.getConfig(reqOpts)),
            tracker.guard("overview", api.getOverview(reqOpts)),
          ]);
          if (snapshotSeqRef.current !== seq || abortCtrl.signal.aborted) return;
          callbacks.onCompanyMetadata(
            api.baseUrl,
            overview?.company_name || status.instance_id,
            status.instance_id,
          );
          setData((prev) => ({
            ...EMPTY_COMPANY_DATA,
            status,
            overview: overview ?? prev.overview,
            configSnapshot: configSnapshot ?? prev.configSnapshot,
            pulseEvents: prev.pulseEvents,
          }));
          failedSlicesRef.current = new Set(tracker.failures);
          setSyncError(formatPartialSyncError(tracker.failures));
          if (tracker.failures.length === 0) {
            setLastSyncedAt(Date.now());
          }
          return;
        }

        const tracker = createSubFetchTracker();
        const [
          overviewRes,
          digestRes,
          agentsRes,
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
          appViewsRes,
        ] = await Promise.all([
          tracker.guard("overview", api.getOverview(reqOpts)),
          tracker.guard("digest", api.getDigest(undefined, reqOpts)),
          tracker.guard(
            "agents",
            api.callAction<{ agents: AgentItem[] }>("agent.list", { limit: 100 }, reqOpts),
          ),
          tracker.guard("briefings", api.listBriefings({ limit: 25, ...reqOpts })),
          tracker.guard(
            "work",
            api.callAction<{ items: WorkItem[]; next_cursor?: string | null }>(
              "work.list",
              { concise: false, limit: 60 },
              reqOpts,
            ),
          ),
          tracker.guard("shifts", api.listShifts(undefined, 40, reqOpts)),
          tracker.guard("inbox", api.listInbox({ limit: 100, ...reqOpts })),
          tracker.guard(
            "policies",
            api.callAction<{ policies: PolicyItem[] }>(
              "policy.list",
              { include_statements: true, limit: 100 },
              reqOpts,
            ),
          ),
          tracker.guard(
            "policy bindings",
            api.callAction<{ bindings: PolicyBindingItem[] }>(
              "policy.list",
              { mode: "bindings" },
              reqOpts,
            ),
          ),
          tracker.guard(
            "timers",
            api.callAction<{ timers: TimerItem[] }>("timer.list", { limit: 100 }, reqOpts),
          ),
          tracker.guard(
            "accounts",
            api.callAction<{ accounts: LedgerAccountItem[] }>(
              "ledger.accounts",
              { mode: "list" },
              reqOpts,
            ),
          ),
          tracker.guard(
            "transactions",
            api.callAction<{ transactions: LedgerTxItem[]; next_cursor?: string | null }>(
              "ledger.transactions",
              { limit: 60 },
              reqOpts,
            ),
          ),
          tracker.guard(
            "trial balance",
            api.callAction<TrialBalanceReport>("ledger.report", { kind: "trial_balance" }, reqOpts),
          ),
          tracker.guard(
            "income statement",
            api.callAction<IncomeStatementReport>(
              "ledger.report",
              { kind: "income_statement" },
              reqOpts,
            ),
          ),
          tracker.guard(
            "usage summary",
            api.callAction<UsageSummary>("usage.report", { mode: "summary" }, reqOpts),
          ),
          tracker.guard(
            "usage records",
            api.callAction<{ records: UsageRecordItem[] }>(
              "usage.report",
              { mode: "raw", limit: 200 },
              reqOpts,
            ),
          ),
          tracker.guard("connectors", api.listConnectors(reqOpts)),
          tracker.guard("connector catalog", api.listConnectorCatalog(reqOpts)),
          tracker.guard(
            "outbox",
            api.callAction<{ outbox: OutboxItem[] }>("outbox.list", { limit: 100 }, reqOpts),
          ),
          tracker.guard(
            "audit log",
            api.callAction<{ entries: AuditEntryItem[]; next_cursor?: string | null }>(
              "audit.list",
              { limit: 60 },
              reqOpts,
            ),
          ),
          tracker.guard("config", api.getConfig(reqOpts)),
          tracker.guard("repository files", api.listRepoFiles("main", "", reqOpts)),
          tracker.guard("repository log", api.listRepoLog(30, "", "main", reqOpts)),
          tracker.guard("repository branches", api.listRepoBranches("", reqOpts)),
          tracker.guard("company views", api.listAppViews(reqOpts)),
        ]);

        if (snapshotSeqRef.current !== seq || abortCtrl.signal.aborted) return;

        const loadedRepoFiles = repoFilesRes ? (repoFilesRes.files ?? []) : null;
        const repoWidgetsRes = appViewsRes ? (appViewsRes.views ?? []).map(mapAppViewSummary) : null;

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

        // Preserve previously loaded slices whenever an individual sub-fetch fails (REQ-REF-18).
        setData((prev) => ({
          status,
          overview: overviewRes ?? prev.overview,
          digest: digestRes ?? prev.digest,
          agents: agentsRes ? (agentsRes.agents ?? []) : prev.agents,
          briefings: briefingsRes ? (briefingsRes.briefings ?? []) : prev.briefings,
          briefingsNextCursor: briefingsRes
            ? (briefingsRes.next_cursor ?? null)
            : prev.briefingsNextCursor,
          workItems: workRes ? (workRes.items ?? []) : prev.workItems,
          workNextCursor: workRes ? (workRes.next_cursor ?? null) : prev.workNextCursor,
          shifts: shiftsRes ? (shiftsRes.shifts ?? []) : prev.shifts,
          shiftsNextCursor: shiftsRes ? (shiftsRes.next_cursor ?? null) : prev.shiftsNextCursor,
          inboxItems: inboxRes ? (inboxRes.items ?? []) : prev.inboxItems,
          policies: policiesRes ? (policiesRes.policies ?? []) : prev.policies,
          policyBindings: bindingsRes ? (bindingsRes.bindings ?? []) : prev.policyBindings,
          timers: timersRes ? (timersRes.timers ?? []) : prev.timers,
          accounts: accountsRes ? (accountsRes.accounts ?? []) : prev.accounts,
          transactions: txRes ? (txRes.transactions ?? []) : prev.transactions,
          txNextCursor: txRes ? (txRes.next_cursor ?? null) : prev.txNextCursor,
          trialBalance: tbRes ?? prev.trialBalance,
          incomeStatement: isRes ?? prev.incomeStatement,
          usageSummary: usageSumRes ?? prev.usageSummary,
          usageRecords: usageRawRes ? (usageRawRes.records ?? []) : prev.usageRecords,
          connectors: connRes ? (connRes.connectors ?? []) : prev.connectors,
          catalog: catRes ? (catRes.adapters ?? []) : prev.catalog,
          catalogPresets: catRes ? (catRes.presets ?? []) : prev.catalogPresets,
          outbox: outboxRes ? (outboxRes.outbox ?? []) : prev.outbox,
          auditEntries: auditRes ? (auditRes.entries ?? []) : prev.auditEntries,
          auditNextCursor: auditRes ? (auditRes.next_cursor ?? null) : prev.auditNextCursor,
          configSnapshot: configRes ?? prev.configSnapshot,
          repoFiles: loadedRepoFiles ?? prev.repoFiles,
          repoWidgets: repoWidgetsRes ?? prev.repoWidgets,
          repoCommits: repoLogRes ? (repoLogRes.commits ?? []) : prev.repoCommits,
          repoBranches: repoBranchesRes ? (repoBranchesRes.branches ?? []) : prev.repoBranches,
          pulseEvents: prev.pulseEvents,
        }));
        failedSlicesRef.current = new Set(tracker.failures);
        setSyncError(formatPartialSyncError(tracker.failures));
        if (tracker.failures.length === 0) {
          setLastSyncedAt(Date.now());
        }
      } catch (err) {
        if (isAbortError(err)) return;
        if (!(err instanceof AdminApiError && err.status === 401)) {
          failedSlicesRef.current.add("company snapshot");
          setSyncError(
            err instanceof Error
              ? `Sync error: ${err.message}. Showing last verified data.`
              : "Sync error. Showing last verified data.",
          );
        }
        throw err;
      } finally {
        if (snapshotSeqRef.current === seq) {
          setLoadingData(false);
        }
      }
    },
    [resetSnapshot],
  );

  const runTopicBatch = useCallback(
    async (
      api: SourdoughAdminClient,
      batchTopics: Set<string>,
      callbacks: SnapshotSyncCallbacks,
    ) => {
      if (batchTopics.has("sse.replay_gap")) {
        await fetchSnapshot(api, callbacks);
        return;
      }

      const abortCtrl = new AbortController();
      topicAbortRef.current = abortCtrl;
      const snapSeqAtStart = snapshotSeqRef.current;
      const topicSeq = ++topicSeqRef.current;
      const reqOpts = { signal: abortCtrl.signal };

      const tracker = createSubFetchTracker();
      const patch: Partial<CompanyDataState> = {};
      const tasks: Array<Promise<void>> = [];

      tasks.push(
        Promise.all([
          tracker.guard("overview", api.getOverview(reqOpts)),
          tracker.guard("digest", api.getDigest(undefined, reqOpts)),
        ]).then(([ov, dg]) => {
          if (ov) patch.overview = ov;
          if (dg) patch.digest = dg;
        }),
      );

      const hasPrefix = (prefixes: string[]) =>
        Array.from(batchTopics).some((t) => prefixes.some((p) => t.startsWith(p)));

      if (hasPrefix(["company.paused", "company.resumed"])) {
        tasks.push(
          tracker.guard("status", api.status(reqOpts)).then((st) => {
            if (st) patch.status = st;
          }),
        );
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
        tasks.push(
          Promise.all([
            tracker.guard("shifts", api.listShifts(undefined, 40, reqOpts)),
            tracker.guard("inbox", api.listInbox({ limit: 100, ...reqOpts })),
            tracker.guard(
              "usage records",
              api.callAction<{ records: UsageRecordItem[] }>(
                "usage.report",
                { mode: "raw", limit: 200 },
                reqOpts,
              ),
            ),
            tracker.guard(
              "usage summary",
              api.callAction<UsageSummary>("usage.report", { mode: "summary" }, reqOpts),
            ),
          ]).then(([sh, inb, ur, us]) => {
            if (sh) {
              patch.shifts = sh.shifts ?? [];
              patch.shiftsNextCursor = sh.next_cursor ?? null;
            }
            if (inb) patch.inboxItems = inb.items ?? [];
            if (ur) patch.usageRecords = ur.records ?? [];
            if (us) patch.usageSummary = us;
          }),
        );
      }
      if (hasPrefix(["work.", "company.published"])) {
        tasks.push(
          tracker
            .guard(
              "work",
              api.callAction<{ items: WorkItem[]; next_cursor?: string | null }>(
                "work.list",
                { concise: false, limit: 60 },
                reqOpts,
              ),
            )
            .then((wk) => {
              if (wk) {
                patch.workItems = wk.items ?? [];
                patch.workNextCursor = wk.next_cursor ?? null;
              }
            }),
        );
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
        tasks.push(
          tracker.guard("repository branches", api.listRepoBranches("", reqOpts)).then((br) => {
            if (br) patch.repoBranches = br.branches ?? [];
          }),
        );
      }
      if (hasPrefix(["company.published", "agent.sync_conflict"])) {
        tasks.push(
          Promise.all([
            tracker.guard("repository files", api.listRepoFiles("main", "", reqOpts)),
            tracker.guard("repository log", api.listRepoLog(30, "", "main", reqOpts)),
            tracker.guard("company views", api.listAppViews(reqOpts)),
          ]).then(([rf, rl, av]) => {
            if (rf) patch.repoFiles = rf.files ?? [];
            if (av) patch.repoWidgets = (av.views ?? []).map(mapAppViewSummary);
            if (rl) patch.repoCommits = rl.commits ?? [];
          }),
        );
      }
      if (hasPrefix(["work.", "board."])) {
        tasks.push(
          tracker.guard("briefings", api.listBriefings({ limit: 25, ...reqOpts })).then((b) => {
            if (b) {
              patch.briefings = b.briefings ?? [];
              patch.briefingsNextCursor = b.next_cursor ?? null;
            }
          }),
        );
      }
      if (hasPrefix(["agent.", "policy."])) {
        tasks.push(
          Promise.all([
            tracker.guard(
              "agents",
              api.callAction<{ agents: AgentItem[] }>("agent.list", { limit: 100 }, reqOpts),
            ),
            tracker.guard(
              "policies",
              api.callAction<{ policies: PolicyItem[] }>(
                "policy.list",
                { include_statements: true, limit: 100 },
                reqOpts,
              ),
            ),
            tracker.guard(
              "policy bindings",
              api.callAction<{ bindings: PolicyBindingItem[] }>(
                "policy.list",
                { mode: "bindings" },
                reqOpts,
              ),
            ),
          ]).then(([ag, pl, bd]) => {
            if (ag) patch.agents = ag.agents ?? [];
            if (pl) patch.policies = pl.policies ?? [];
            if (bd) patch.policyBindings = bd.bindings ?? [];
          }),
        );
      }
      if (hasPrefix(["ledger."])) {
        tasks.push(
          Promise.all([
            tracker.guard(
              "accounts",
              api.callAction<{ accounts: LedgerAccountItem[] }>(
                "ledger.accounts",
                { mode: "list" },
                reqOpts,
              ),
            ),
            tracker.guard(
              "transactions",
              api.callAction<{ transactions: LedgerTxItem[]; next_cursor?: string | null }>(
                "ledger.transactions",
                { limit: 60 },
                reqOpts,
              ),
            ),
            tracker.guard(
              "trial balance",
              api.callAction<TrialBalanceReport>(
                "ledger.report",
                { kind: "trial_balance" },
                reqOpts,
              ),
            ),
            tracker.guard(
              "income statement",
              api.callAction<IncomeStatementReport>(
                "ledger.report",
                { kind: "income_statement" },
                reqOpts,
              ),
            ),
          ]).then(([ac, tx, tb, is]) => {
            if (ac) patch.accounts = ac.accounts ?? [];
            if (tx) {
              patch.transactions = tx.transactions ?? [];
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
            tracker.guard("connectors", api.listConnectors(reqOpts)),
            tracker.guard(
              "outbox",
              api.callAction<{ outbox: OutboxItem[] }>("outbox.list", { limit: 100 }, reqOpts),
            ),
          ]).then(([cn, ob]) => {
            if (cn) patch.connectors = cn.connectors ?? [];
            if (ob) patch.outbox = ob.outbox ?? [];
          }),
        );
      }

      try {
        await Promise.all(tasks);
      } catch (err) {
        if (isAbortError(err)) return;
        throw err;
      }

      // Guard against disconnect, company switch, or superseding full snapshot.
      if (
        abortCtrl.signal.aborted ||
        snapshotSeqRef.current !== snapSeqAtStart ||
        topicSeqRef.current !== topicSeq
      ) {
        return;
      }

      if (Object.keys(patch).length > 0) {
        if ("workItems" in patch) sliceRevRef.current.work += 1;
        if ("shifts" in patch) sliceRevRef.current.shifts += 1;
        if ("briefings" in patch) sliceRevRef.current.briefings += 1;
        setData((prev) => ({ ...prev, ...patch }));
      }
      // Update only attempted slice statuses so a narrow topic refresh never clears unrelated failures.
      for (const label of tracker.attempted) {
        failedSlicesRef.current.delete(label);
      }
      for (const label of tracker.failures) {
        failedSlicesRef.current.add(label);
      }
      const remainingFailures = Array.from(failedSlicesRef.current);
      setSyncError(formatPartialSyncError(remainingFailures));
      if (tracker.failures.length === 0 && remainingFailures.length === 0) {
        setLastSyncedAt(Date.now());
      }
    },
    [fetchSnapshot],
  );

  // Single-flight coalescing queue: preserves forward progress under bursty SSE streams
  // while still aborting cleanly on disconnect, instance switch, or full snapshot resync.
  const refreshTopics = useCallback(
    async (
      api: SourdoughAdminClient,
      topics: Set<string>,
      callbacks: SnapshotSyncCallbacks,
    ) => {
      if (topics.has("sse.replay_gap")) {
        queuedTopicsRef.current.clear();
        queuedTargetRef.current = null;
        await fetchSnapshot(api, callbacks);
        return;
      }

      for (const topic of topics) {
        queuedTopicsRef.current.add(topic);
      }
      queuedTargetRef.current = { api, callbacks };

      if (topicDrainPromiseRef.current !== null) {
        await topicDrainPromiseRef.current;
        return;
      }

      const startSnapSeq = snapshotSeqRef.current;
      let drainPromise: Promise<void> | null = null;
      drainPromise = (async () => {
        try {
          while (
            queuedTopicsRef.current.size > 0 &&
            snapshotSeqRef.current === startSnapSeq
          ) {
            const batch = new Set(queuedTopicsRef.current);
            queuedTopicsRef.current.clear();
            const target = queuedTargetRef.current ?? { api, callbacks };
            await runTopicBatch(target.api, batch, target.callbacks);
          }
        } finally {
          if (topicDrainPromiseRef.current === drainPromise) {
            topicDrainPromiseRef.current = null;
          }
        }
      })();
      topicDrainPromiseRef.current = drainPromise;
      await drainPromise;
    },
    [fetchSnapshot, runTopicBatch],
  );

  const loadMoreWork = useCallback(
    async (client: SourdoughAdminClient | null) => {
      if (!client || !data.workNextCursor) return;
      const snapSeq = snapshotSeqRef.current;
      const sliceRev = sliceRevRef.current.work;
      const res = await client.callAction<{ items: WorkItem[]; next_cursor?: string | null }>(
        "work.list",
        { concise: false, limit: 60, cursor: data.workNextCursor },
      );
      if (snapshotSeqRef.current !== snapSeq || sliceRevRef.current.work !== sliceRev) return;
      setData((prev) => ({
        ...prev,
        workItems: [...prev.workItems, ...(res.items ?? [])],
        workNextCursor: res.next_cursor ?? null,
      }));
    },
    [data.workNextCursor],
  );

  const loadMoreShifts = useCallback(
    async (client: SourdoughAdminClient | null) => {
      if (!client || !data.shiftsNextCursor) return;
      const snapSeq = snapshotSeqRef.current;
      const sliceRev = sliceRevRef.current.shifts;
      const res = await client.listShifts(undefined, 40, { cursor: data.shiftsNextCursor });
      if (snapshotSeqRef.current !== snapSeq || sliceRevRef.current.shifts !== sliceRev) return;
      setData((prev) => ({
        ...prev,
        shifts: [...prev.shifts, ...(res.shifts ?? [])],
        shiftsNextCursor: res.next_cursor ?? null,
      }));
    },
    [data.shiftsNextCursor],
  );

  const loadMoreBriefings = useCallback(
    async (client: SourdoughAdminClient | null) => {
      if (!client || !data.briefingsNextCursor) return;
      const snapSeq = snapshotSeqRef.current;
      const sliceRev = sliceRevRef.current.briefings;
      const res = await client.listBriefings({ limit: 25, cursor: data.briefingsNextCursor });
      if (snapshotSeqRef.current !== snapSeq || sliceRevRef.current.briefings !== sliceRev) return;
      setData((prev) => ({
        ...prev,
        briefings: [...prev.briefings, ...(res.briefings ?? [])],
        briefingsNextCursor: res.next_cursor ?? null,
      }));
    },
    [data.briefingsNextCursor],
  );

  const loadMoreAudit = useCallback(
    async (client: SourdoughAdminClient | null) => {
      if (!client || !data.auditNextCursor) return;
      const snapSeq = snapshotSeqRef.current;
      const sliceRev = sliceRevRef.current.audit;
      const res = await client.callAction<{ entries: AuditEntryItem[]; next_cursor?: string | null }>(
        "audit.list",
        { limit: 60, cursor: data.auditNextCursor },
      );
      if (snapshotSeqRef.current !== snapSeq || sliceRevRef.current.audit !== sliceRev) return;
      setData((prev) => ({
        ...prev,
        auditEntries: [...prev.auditEntries, ...(res.entries ?? [])],
        auditNextCursor: res.next_cursor ?? null,
      }));
    },
    [data.auditNextCursor],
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

export function useCompanySnapshot(): SnapshotContextValue {
  const ctx = useContext(SnapshotContext);
  if (!ctx) throw new Error("useCompanySnapshot must be used inside SnapshotProvider.");
  return ctx;
}
