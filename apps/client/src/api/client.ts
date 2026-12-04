import type {
  AdminOverview,
  AdminStatus,
  BoardDigest,
  BriefingItem,
  ConfigSnapshot,
  ConnectorCatalogEntry,
  ConnectorItem,
  ConnectorViewResponse,
  InboxItem,
  RepoBranchItem,
  RepoCommitItem,
  RepoFileContent,
  RepoFileEntry,
  ShiftItem,
  ShiftTranscript,
} from "./types";

export class AdminApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly hint?: string;

  constructor(status: number, code: string, message: string, hint?: string) {
    super(message);
    this.name = "AdminApiError";
    this.status = status;
    this.code = code;
    this.hint = hint;
  }
}

export class SourdoughAdminClient {
  readonly baseUrl: string;
  private readonly token: string;

  constructor(baseUrl: string, token = "") {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.token = token.trim();
  }

  private headers(extra?: Record<string, string>): Record<string, string> {
    const out: Record<string, string> = {
      Accept: "application/json",
      ...extra,
    };
    if (this.token) {
      out.Authorization = `Bearer ${this.token}`;
    }
    return out;
  }

  private async request<T>(path: string, init?: RequestInit): Promise<T> {
    const res = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      headers: this.headers(init?.headers as Record<string, string> | undefined),
    });
    const text = await res.text();
    let parsed: unknown = {};
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        parsed = { detail: text };
      }
    }
    if (!res.ok) {
      const obj = (parsed && typeof parsed === "object" ? parsed : {}) as Record<string, unknown>;
      throw new AdminApiError(
        res.status,
        typeof obj.code === "string" ? obj.code : `http_${res.status}`,
        typeof obj.detail === "string"
          ? obj.detail
          : typeof obj.title === "string"
            ? obj.title
            : `Request failed with HTTP ${res.status}`,
        typeof obj.hint === "string" ? obj.hint : undefined,
      );
    }
    return parsed as T;
  }

  health(): Promise<{ ok: boolean; service: string }> {
    return this.request("/healthz");
  }

  status(): Promise<AdminStatus> {
    return this.request("/v1/admin/status");
  }

  getOverview(): Promise<AdminOverview> {
    return this.request("/v1/admin/overview");
  }

  getDigest(sinceNs?: number): Promise<BoardDigest> {
    const q = sinceNs !== undefined ? `?since_ns=${encodeURIComponent(String(sinceNs))}` : "";
    return this.request(`/v1/admin/digest${q}`);
  }

  ackBoardVisit(ackAtNs?: number): Promise<{ ack_at_ns: number; actor_id: string }> {
    return this.request("/v1/admin/board/ack", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(ackAtNs !== undefined ? { ack_at_ns: ackAtNs } : {}),
    });
  }

  approveWork(
    workId: string,
    expectedVersion: number,
    title = "",
  ): Promise<{
    work_id: string;
    status: string;
    version: number;
    merged_branch: string | null;
    commit_sha: string | null;
    changed_files: string[];
    unblocked_work_ids: string[];
  }> {
    return this.request(`/v1/admin/work/${encodeURIComponent(workId)}/approve`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ expected_version: expectedVersion, title }),
    });
  }

  async callAction<T = Record<string, unknown>>(
    action: string,
    args: Record<string, unknown> = {},
    options?: { idempotencyKey?: string; dryRun?: boolean },
  ): Promise<T> {
    const res = await this.request<{ ok: boolean; action: string; data: T }>(
      "/v1/admin/actions/call",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action,
          args,
          idempotency_key: options?.idempotencyKey,
          dry_run: options?.dryRun ?? false,
        }),
      },
    );
    return res.data;
  }

  bootstrap(payload: {
    team: Record<string, unknown>;
    repo_files_b64?: Record<string, string>;
    start?: boolean;
    kickoff_message?: string;
  }): Promise<Record<string, unknown>> {
    return this.request("/v1/admin/bootstrap", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  engagePause(scope: string, reason: string): Promise<{ scope: string; revoked_tokens: number }> {
    return this.request("/v1/admin/pause", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scope, reason }),
    });
  }

  resumePause(scope: string): Promise<{ scope: string; resumed: boolean }> {
    return this.request(`/v1/admin/pause/${encodeURIComponent(scope)}`, {
      method: "DELETE",
    });
  }

  getConfig(): Promise<ConfigSnapshot> {
    return this.request("/v1/admin/config");
  }

  patchConfig(payload: {
    patch: Record<string, unknown>;
    base_hash: string;
    replace_paths?: string[];
  }): Promise<{
    config: Record<string, unknown>;
    base_hash: string;
    env_overrides: Record<string, string>;
  }> {
    return this.request("/v1/admin/config", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  exportBundle(): Promise<Record<string, unknown>> {
    return this.request("/v1/admin/export", { method: "POST" });
  }

  listRepoFiles(ref = "main", prefix = ""): Promise<{ files: RepoFileEntry[] }> {
    const q = new URLSearchParams({ ref, prefix });
    return this.request(`/v1/admin/repos/files?${q.toString()}`);
  }

  readRepoFile(path: string, ref = "main"): Promise<RepoFileContent> {
    const q = new URLSearchParams({ path, ref });
    return this.request(`/v1/admin/repos/file?${q.toString()}`);
  }

  listRepoLog(limit = 20, path = "", ref = "main"): Promise<{ commits: RepoCommitItem[] }> {
    const q = new URLSearchParams({ ref, path, limit: String(limit) });
    return this.request(`/v1/admin/repos/log?${q.toString()}`);
  }

  listRepoBranches(prefix = ""): Promise<{ prefix: string; branches: RepoBranchItem[] }> {
    const q = prefix ? `?prefix=${encodeURIComponent(prefix)}` : "";
    return this.request(`/v1/admin/repos/branches${q}`);
  }

  diffRepo(base: string, head: string, path = ""): Promise<{ diff: string; truncated: boolean }> {
    const q = new URLSearchParams({ base, head, path });
    return this.request(`/v1/admin/repos/diff?${q.toString()}`);
  }

  rollbackAgentRepo(
    agentId: string,
    targetSha: string,
    reason: string,
  ): Promise<{ agent_id: string; commit_sha: string; target_sha: string }> {
    return this.request(`/v1/admin/repos/agents/${encodeURIComponent(agentId)}/rollback`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target_sha: targetSha, reason }),
    });
  }

  listBriefings(opts?: {
    cursor?: string;
    limit?: number;
    sinceNs?: number;
  }): Promise<{ briefings: BriefingItem[]; next_cursor: string | null }> {
    const q = new URLSearchParams({ limit: String(opts?.limit ?? 20) });
    if (opts?.cursor) q.set("cursor", opts.cursor);
    if (opts?.sinceNs !== undefined) q.set("since_ns", String(opts.sinceNs));
    return this.request(`/v1/admin/briefings?${q.toString()}`);
  }

  listShifts(
    agentId?: string,
    limit = 30,
    opts?: { status?: string; cursor?: string },
  ): Promise<{ shifts: ShiftItem[]; next_cursor?: string | null }> {
    const q = new URLSearchParams({ limit: String(limit) });
    if (agentId) q.set("agent_id", agentId);
    if (opts?.status) q.set("status", opts.status);
    if (opts?.cursor) q.set("cursor", opts.cursor);
    return this.request(`/v1/admin/shifts?${q.toString()}`);
  }

  getShiftTranscript(shiftId: string): Promise<ShiftTranscript> {
    return this.request(`/v1/admin/shifts/${encodeURIComponent(shiftId)}/transcript`);
  }

  listInbox(opts?: {
    agentId?: string;
    state?: string;
    limit?: number;
  }): Promise<{ items: InboxItem[] }> {
    const q = new URLSearchParams({ limit: String(opts?.limit ?? 100) });
    if (opts?.agentId) q.set("agent_id", opts.agentId);
    if (opts?.state) q.set("state", opts.state);
    return this.request(`/v1/admin/inbox?${q.toString()}`);
  }

  retryInbox(itemId: string): Promise<{ item_id: string; agent_id: string; state: string }> {
    return this.request(`/v1/admin/inbox/${encodeURIComponent(itemId)}/retry`, { method: "POST" });
  }

  cancelInbox(itemId: string): Promise<{ item_id: string; agent_id: string; state: string }> {
    return this.request(`/v1/admin/inbox/${encodeURIComponent(itemId)}/cancel`, { method: "POST" });
  }

  resolveOutbox(
    outboxId: string,
    outcome: "succeeded" | "failed",
    reason = "",
  ): Promise<{ outbox_id: string; state: string; resolved_by: string }> {
    return this.request(`/v1/admin/outbox/${encodeURIComponent(outboxId)}/resolve`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ outcome, reason }),
    });
  }

  steerAgent(
    agentId: string,
    mode: "follow_up" | "interrupt_redirect",
    message: string,
  ): Promise<{
    agent_id: string;
    mode: string;
    inbox_item_id: string;
    interrupted_shift_id: string | null;
    interrupted: boolean;
    paused?: boolean;
    pause_scope?: string | null;
  }> {
    return this.request(`/v1/admin/agents/${encodeURIComponent(agentId)}/steer`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode, message }),
    });
  }

  listConnectorCatalog(): Promise<{ adapters: ConnectorCatalogEntry[] }> {
    return this.request("/v1/admin/connectors/catalog");
  }

  listConnectors(): Promise<{ connectors: ConnectorItem[] }> {
    return this.request("/v1/admin/connectors");
  }

  registerConnector(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
    return this.request("/v1/admin/connectors", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  patchConnector(
    name: string,
    payload: Record<string, unknown>,
  ): Promise<Record<string, unknown>> {
    return this.request(`/v1/admin/connectors/${encodeURIComponent(name)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  startConnectorOauth(name: string): Promise<{
    name: string;
    state: string;
    authorize_url: string;
    token_url: string;
    scopes: string[];
    pkce_required: boolean;
  }> {
    return this.request(`/v1/admin/connectors/${encodeURIComponent(name)}/oauth/start`, {
      method: "POST",
    });
  }

  syncConnector(name: string): Promise<{ name: string; actions: string[] }> {
    return this.request(`/v1/admin/connectors/${encodeURIComponent(name)}/sync`, {
      method: "POST",
    });
  }

  testConnector(name: string): Promise<{ name: string; ok: boolean; detail: string }> {
    return this.request(`/v1/admin/connectors/${encodeURIComponent(name)}/test`, {
      method: "POST",
    });
  }

  reconcileConnector(
    name: string,
    idempotencyKey: string,
  ): Promise<{ outbox_id: string; outcome: string; state: string; detail?: string }> {
    return this.request(`/v1/admin/connectors/${encodeURIComponent(name)}/reconcile`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ idempotency_key: idempotencyKey }),
    });
  }

  deleteConnector(name: string): Promise<{ name: string; deleted: boolean }> {
    return this.request(`/v1/admin/connectors/${encodeURIComponent(name)}`, { method: "DELETE" });
  }

  fetchConnectorView(
    name: string,
    viewId: string,
    refresh = false,
  ): Promise<ConnectorViewResponse> {
    const q = refresh ? "?refresh=true" : "";
    return this.request(
      `/v1/connectors/${encodeURIComponent(name)}/views/${encodeURIComponent(viewId)}${q}`,
    );
  }
}
