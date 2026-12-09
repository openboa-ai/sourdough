import type {
  AdminOverview,
  AdminStatus,
  AgentItem,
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
} from "../../api/types";
import { ALL_SNAPSHOT_SLICES, type SnapshotSliceId } from "../queryKeys";

export interface PaginatedWorkSlice {
  items: WorkItem[];
  nextCursor: string | null;
}

export interface PaginatedShiftsSlice {
  shifts: ShiftItem[];
  nextCursor: string | null;
}

export interface PaginatedBriefingsSlice {
  briefings: BriefingItem[];
  nextCursor: string | null;
}

export interface PaginatedTransactionsSlice {
  transactions: LedgerTxItem[];
  nextCursor: string | null;
}

export interface PaginatedAuditSlice {
  entries: AuditEntryItem[];
  nextCursor: string | null;
}

export interface CatalogSlice {
  adapters: ConnectorCatalogEntry[];
  presets: ConnectorPresetManifest[];
}

export interface SnapshotSliceDataMap {
  status: AdminStatus;
  overview: AdminOverview;
  digest: BoardDigest;
  agents: AgentItem[];
  briefings: PaginatedBriefingsSlice;
  work: PaginatedWorkSlice;
  shifts: PaginatedShiftsSlice;
  inbox: InboxItem[];
  policies: PolicyItem[];
  policyBindings: PolicyBindingItem[];
  timers: TimerItem[];
  accounts: LedgerAccountItem[];
  transactions: PaginatedTransactionsSlice;
  trialBalance: TrialBalanceReport;
  incomeStatement: IncomeStatementReport;
  usageSummary: UsageSummary;
  usageRecords: UsageRecordItem[];
  connectors: ConnectorItem[];
  catalog: CatalogSlice;
  outbox: OutboxItem[];
  audit: PaginatedAuditSlice;
  config: ConfigSnapshot;
  repoFiles: RepoFileEntry[];
  repoCommits: RepoCommitItem[];
  repoBranches: RepoBranchItem[];
  appViews: LoadedRepoWidget[];
}

export interface CoreDomainData {
  status: AdminStatus | null;
  overview: AdminOverview | null;
  digest: BoardDigest | null;
  configSnapshot: ConfigSnapshot | null;
  agents: AgentItem[];
  briefings: BriefingItem[];
  briefingsNextCursor: string | null;
}

export interface ExecutionDomainData {
  workItems: WorkItem[];
  workNextCursor: string | null;
  shifts: ShiftItem[];
  shiftsNextCursor: string | null;
  inboxItems: InboxItem[];
  timers: TimerItem[];
}

export interface GovernanceDomainData {
  policies: PolicyItem[];
  policyBindings: PolicyBindingItem[];
  auditEntries: AuditEntryItem[];
  auditNextCursor: string | null;
}

export interface FinanceDomainData {
  accounts: LedgerAccountItem[];
  transactions: LedgerTxItem[];
  txNextCursor: string | null;
  trialBalance: TrialBalanceReport | null;
  incomeStatement: IncomeStatementReport | null;
  usageSummary: UsageSummary | null;
  usageRecords: UsageRecordItem[];
}

export interface EcosystemDomainData {
  connectors: ConnectorItem[];
  catalog: ConnectorCatalogEntry[];
  catalogPresets: ConnectorPresetManifest[];
  outbox: OutboxItem[];
  repoFiles: RepoFileEntry[];
  repoWidgets: LoadedRepoWidget[];
  repoCommits: RepoCommitItem[];
  repoBranches: RepoBranchItem[];
}

export interface CompanyDataState
  extends CoreDomainData,
    ExecutionDomainData,
    GovernanceDomainData,
    FinanceDomainData,
    EcosystemDomainData {
  pulseEvents: SsePulseEvent[];
}

export interface SnapshotSyncCallbacks {
  onInstanceChanged: () => void;
  onCompanyMetadata: (baseUrl: string, companyName: string, instanceId: string) => void;
}

export interface SliceErrorEntry {
  slice: SnapshotSliceId;
  error: unknown;
}

export const EMPTY_AGENTS: AgentItem[] = [];
export const EMPTY_BRIEFINGS: BriefingItem[] = [];
export const EMPTY_WORK_ITEMS: WorkItem[] = [];
export const EMPTY_SHIFTS: ShiftItem[] = [];
export const EMPTY_INBOX: InboxItem[] = [];
export const EMPTY_POLICIES: PolicyItem[] = [];
export const EMPTY_POLICY_BINDINGS: PolicyBindingItem[] = [];
export const EMPTY_TIMERS: TimerItem[] = [];
export const EMPTY_ACCOUNTS: LedgerAccountItem[] = [];
export const EMPTY_TRANSACTIONS: LedgerTxItem[] = [];
export const EMPTY_USAGE_RECORDS: UsageRecordItem[] = [];
export const EMPTY_CONNECTORS: ConnectorItem[] = [];
export const EMPTY_CATALOG: ConnectorCatalogEntry[] = [];
export const EMPTY_CATALOG_PRESETS: ConnectorPresetManifest[] = [];
export const EMPTY_OUTBOX: OutboxItem[] = [];
export const EMPTY_AUDIT_ENTRIES: AuditEntryItem[] = [];
export const EMPTY_REPO_FILES: RepoFileEntry[] = [];
export const EMPTY_REPO_WIDGETS: LoadedRepoWidget[] = [];
export const EMPTY_REPO_COMMITS: RepoCommitItem[] = [];
export const EMPTY_REPO_BRANCHES: RepoBranchItem[] = [];

export const FULL_COMPANY_SLICES: readonly SnapshotSliceId[] = ALL_SNAPSHOT_SLICES.filter(
  (slice) => slice !== "status",
);
export const DAY0_SLICES: readonly SnapshotSliceId[] = ["config", "overview"];
export const NON_DAY0_SLICES: readonly SnapshotSliceId[] = ALL_SNAPSHOT_SLICES.filter(
  (slice) => slice !== "status" && slice !== "config" && slice !== "overview",
);
