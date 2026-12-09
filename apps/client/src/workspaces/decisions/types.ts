import type {
  ApprovalItem,
  BriefingItem,
  OutboxItem,
  RepoBranchItem,
  WorkEntryItem,
  WorkItem,
} from "../../api/types";

export type InboxEntry =
  | { kind: "approval"; id: string; work: WorkItem; atNs: number }
  | { kind: "approval_request"; id: string; approval: ApprovalItem; atNs: number }
  | { kind: "elicitation"; id: string; work: WorkItem; entry: WorkEntryItem; atNs: number }
  | { kind: "outbox"; id: string; outbox: OutboxItem; atNs: number }
  | { kind: "branch"; id: string; branch: RepoBranchItem; atNs: number }
  | { kind: "briefing"; id: string; briefing: BriefingItem; atNs: number };
