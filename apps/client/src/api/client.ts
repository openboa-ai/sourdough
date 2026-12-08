import type {
  AdminOverview,
  AdminStatus,
  AppViewListResponse,
  AppViewRenderResponse,
  BoardDigest,
  BriefingItem,
  CompanyScorecardResponse,
  ConfigSnapshot,
  ConnectorCatalogEntry,
  ConnectorItem,
  ConnectorPresetManifest,
  ConnectorViewResponse,
  InboxItem,
  RepoBranchItem,
  RepoCommitItem,
  RepoFileContent,
  RepoFileEntry,
  RepoFileWriteResponse,
  ShiftItem,
  ShiftTranscript,
} from "./types";

export const DEFAULT_REQUEST_TIMEOUT_MS = 15_000;

interface RequestOptions {
  signal?: AbortSignal;
  timeoutMs?: number;
}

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

export function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof AdminApiError && err.code === "aborted") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

function normalizeHeaders(headers?: HeadersInit): Record<string, string> {
  if (!headers) return {};
  if (headers instanceof Headers) {
    const out: Record<string, string> = {};
    headers.forEach((value, key) => {
      out[key] = value;
    });
    return out;
  }
  if (Array.isArray(headers)) {
    return Object.fromEntries(headers);
  }
  return { ...headers };
}

function createTimedSignal(
  timeoutMs: number,
  callerSignal?: AbortSignal,
): {
  signal: AbortSignal;
  didTimeout: () => boolean;
  cleanup: () => void;
} {
  const controller = new AbortController();
  let timedOut = false;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const onCallerAbort = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
    if (!controller.signal.aborted) {
      controller.abort(callerSignal?.reason);
    }
  };
  if (callerSignal) {
    if (callerSignal.aborted) {
      controller.abort(callerSignal.reason);
      return {
        signal: controller.signal,
        didTimeout: () => false,
        cleanup: () => undefined,
      };
    }
    callerSignal.addEventListener("abort", onCallerAbort, { once: true });
  }

  if (timeoutMs > 0 && Number.isFinite(timeoutMs)) {
    timer = setTimeout(() => {
      timer = null;
      if (controller.signal.aborted) return;
      timedOut = true;
      controller.abort();
    }, timeoutMs);
  }

  return {
    signal: controller.signal,
    didTimeout: () => timedOut,
    cleanup: () => {
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      if (callerSignal) callerSignal.removeEventListener("abort", onCallerAbort);
    },
  };
}

export class SourdoughAdminClient {
  readonly baseUrl: string;
  private readonly token: string;
  private readonly defaultTimeoutMs: number;

  constructor(baseUrl: string, token = "", defaultTimeoutMs = DEFAULT_REQUEST_TIMEOUT_MS) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.token = token.trim();
    this.defaultTimeoutMs = defaultTimeoutMs;
  }

  private headers(extra?: HeadersInit): Record<string, string> {
    const out: Record<string, string> = {
      Accept: "application/json",
      ...normalizeHeaders(extra),
    };
    if (this.token) {
      out.Authorization = `Bearer ${this.token}`;
    }
    return out;
  }

  private async request<T>(
    path: string,
    init?: RequestInit,
    opts?: RequestOptions,
  ): Promise<T> {
    const callerSignal = opts?.signal ?? init?.signal ?? undefined;
    const timeoutMs = opts?.timeoutMs ?? this.defaultTimeoutMs;
    const { signal, didTimeout, cleanup } = createTimedSignal(timeoutMs, callerSignal);

    let res: Response;
    try {
      res = await fetch(`${this.baseUrl}${path}`, {
        ...init,
        signal,
        headers: this.headers(init?.headers),
      });
    } catch (err) {
      cleanup();
      if (didTimeout()) {
        throw new AdminApiError(
          408,
          "request_timeout",
          `Request timed out after ${timeoutMs}ms.`,
          "Check Control Plane responsiveness and retry.",
        );
      }
      if (callerSignal?.aborted || isAbortError(err)) {
        throw new AdminApiError(0, "aborted", "Request aborted.");
      }
      const message = err instanceof Error ? err.message : "Network request failed.";
      throw new AdminApiError(0, "network_error", message);
    }

    let text: string;
    try {
      text = await res.text();
    } catch (err) {
      if (didTimeout()) {
        throw new AdminApiError(
          408,
          "request_timeout",
          `Response body timed out after ${timeoutMs}ms.`,
          "Check Control Plane responsiveness and retry.",
        );
      }
      if (callerSignal?.aborted || isAbortError(err)) {
        throw new AdminApiError(0, "aborted", "Request aborted.");
      }
      const message = err instanceof Error ? err.message : "Failed reading response body.";
      throw new AdminApiError(0, "network_error", message);
    } finally {
      cleanup();
    }

    let parsed: unknown = {};
    let jsonParseFailed = false;
    if (text.trim()) {
      try {
        parsed = JSON.parse(text);
      } catch {
        jsonParseFailed = true;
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

    if (jsonParseFailed) {
      throw new AdminApiError(
        res.status,
        "invalid_json",
        "Control Plane returned malformed JSON response.",
        "Verify proxy/server integrity before retrying mutating actions.",
      );
    }

    return parsed as T;
  }

  health(opts?: RequestOptions): Promise<{ ok: boolean; service: string }> {
    return this.request("/healthz", undefined, opts);
  }

  status(opts?: RequestOptions): Promise<AdminStatus> {
    return this.request("/v1/admin/status", undefined, opts);
  }

  getOverview(opts?: RequestOptions): Promise<AdminOverview> {
    return this.request("/v1/admin/overview", undefined, opts);
  }

  getDigest(sinceNs?: number, opts?: RequestOptions): Promise<BoardDigest> {
    const q = sinceNs !== undefined ? `?since_ns=${encodeURIComponent(String(sinceNs))}` : "";
    return this.request(`/v1/admin/digest${q}`, undefined, opts);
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
    options?: {
      idempotencyKey?: string;
      dryRun?: boolean;
      signal?: AbortSignal;
      timeoutMs?: number;
    },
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
      { signal: options?.signal, timeoutMs: options?.timeoutMs },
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

  getConfig(opts?: RequestOptions): Promise<ConfigSnapshot> {
    return this.request("/v1/admin/config", undefined, opts);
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

  listRepoFiles(
    ref = "main",
    prefix = "",
    opts?: RequestOptions,
  ): Promise<{ files: RepoFileEntry[] }> {
    const q = new URLSearchParams({ ref, prefix });
    return this.request(`/v1/admin/repos/files?${q.toString()}`, undefined, opts);
  }

  readRepoFile(path: string, ref = "main", opts?: RequestOptions): Promise<RepoFileContent> {
    const q = new URLSearchParams({ path, ref });
    return this.request(`/v1/admin/repos/file?${q.toString()}`, undefined, opts);
  }

  writeRepoFile(payload: {
    path: string;
    content: string;
    expected_blob_sha?: string;
    message?: string;
  }): Promise<RepoFileWriteResponse> {
    return this.request("/v1/admin/repos/file", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  getScorecard(
    agentId?: string,
    windowDays = 7,
    opts?: RequestOptions,
  ): Promise<CompanyScorecardResponse> {
    const args: Record<string, unknown> = { window_days: windowDays };
    if (agentId) args.agent_id = agentId;
    return this.callAction<CompanyScorecardResponse>("company.scorecard", args, opts);
  }

  listRepoLog(
    limit = 20,
    path = "",
    ref = "main",
    opts?: RequestOptions,
  ): Promise<{ commits: RepoCommitItem[] }> {
    const q = new URLSearchParams({ ref, path, limit: String(limit) });
    return this.request(`/v1/admin/repos/log?${q.toString()}`, undefined, opts);
  }

  listRepoBranches(
    prefix = "",
    opts?: RequestOptions,
  ): Promise<{ prefix: string; branches: RepoBranchItem[] }> {
    const q = prefix ? `?prefix=${encodeURIComponent(prefix)}` : "";
    return this.request(`/v1/admin/repos/branches${q}`, undefined, opts);
  }

  diffRepo(
    base: string,
    head: string,
    path = "",
    opts?: RequestOptions,
  ): Promise<{ diff: string; truncated: boolean }> {
    const q = new URLSearchParams({ base, head, path });
    return this.request(`/v1/admin/repos/diff?${q.toString()}`, undefined, opts);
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

  listBriefings(
    opts?: {
      cursor?: string;
      limit?: number;
      sinceNs?: number;
    } & RequestOptions,
  ): Promise<{ briefings: BriefingItem[]; next_cursor: string | null }> {
    const q = new URLSearchParams({ limit: String(opts?.limit ?? 20) });
    if (opts?.cursor) q.set("cursor", opts.cursor);
    if (opts?.sinceNs !== undefined) q.set("since_ns", String(opts.sinceNs));
    return this.request(`/v1/admin/briefings?${q.toString()}`, undefined, {
      signal: opts?.signal,
      timeoutMs: opts?.timeoutMs,
    });
  }

  listShifts(
    agentId?: string,
    limit = 30,
    opts?: { status?: string; cursor?: string } & RequestOptions,
  ): Promise<{ shifts: ShiftItem[]; next_cursor?: string | null }> {
    const q = new URLSearchParams({ limit: String(limit) });
    if (agentId) q.set("agent_id", agentId);
    if (opts?.status) q.set("status", opts.status);
    if (opts?.cursor) q.set("cursor", opts.cursor);
    return this.request(`/v1/admin/shifts?${q.toString()}`, undefined, {
      signal: opts?.signal,
      timeoutMs: opts?.timeoutMs,
    });
  }

  getShiftTranscript(shiftId: string, opts?: RequestOptions): Promise<ShiftTranscript> {
    return this.request(
      `/v1/admin/shifts/${encodeURIComponent(shiftId)}/transcript`,
      undefined,
      opts,
    );
  }

  listInbox(
    opts?: {
      agentId?: string;
      state?: string;
      limit?: number;
    } & RequestOptions,
  ): Promise<{ items: InboxItem[] }> {
    const q = new URLSearchParams({ limit: String(opts?.limit ?? 100) });
    if (opts?.agentId) q.set("agent_id", opts.agentId);
    if (opts?.state) q.set("state", opts.state);
    return this.request(`/v1/admin/inbox?${q.toString()}`, undefined, {
      signal: opts?.signal,
      timeoutMs: opts?.timeoutMs,
    });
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

  listConnectorCatalog(
    opts?: RequestOptions,
  ): Promise<{ adapters: ConnectorCatalogEntry[]; presets?: ConnectorPresetManifest[] }> {
    return this.request("/v1/admin/connectors/catalog", undefined, opts);
  }

  listConnectors(opts?: RequestOptions): Promise<{ connectors: ConnectorItem[] }> {
    return this.request("/v1/admin/connectors", undefined, opts);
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

  putSecret(
    key: string,
    value: string,
    allowEphemeral = false,
  ): Promise<{ key: string; secret_ref?: string; stored: boolean; persistent?: boolean }> {
    return this.request(`/v1/admin/secrets/${encodeURIComponent(key)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ value, allow_ephemeral: allowEphemeral }),
    });
  }

  deleteSecret(key: string): Promise<{ key: string; deleted: boolean }> {
    return this.request(`/v1/admin/secrets/${encodeURIComponent(key)}`, {
      method: "DELETE",
    });
  }

  startConnectorOauth(
    name: string,
    redirectUri?: string,
  ): Promise<{
    name: string;
    state: string;
    authorize_url: string;
    token_url: string;
    scopes: string[];
    pkce_required: boolean;
  }> {
    return this.request(`/v1/admin/connectors/${encodeURIComponent(name)}/oauth/start`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(redirectUri ? { redirect_uri: redirectUri } : {}),
    });
  }

  callbackConnectorOauth(
    name: string,
    payload: { code: string; state: string; redirect_uri?: string },
  ): Promise<{ name: string; connected: boolean; adapter_type?: string }> {
    return this.request(`/v1/admin/connectors/${encodeURIComponent(name)}/oauth/callback`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  callbackConnectorOauthByState(payload: {
    code: string;
    state: string;
    redirect_uri?: string;
  }): Promise<{ name: string; connected: boolean; adapter_type?: string }> {
    return this.request("/v1/admin/connectors/oauth/callback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  syncConnector(
    name: string,
    opts?: { preview?: boolean; approve?: boolean; expected_pins?: Record<string, string> },
  ): Promise<{
    name: string;
    actions: string[];
    pending_pins?: Array<{
      name: string;
      summary?: string;
      sha256: string;
      input_schema?: Record<string, unknown>;
    }>;
    approved?: boolean;
  }> {
    return this.request(`/v1/admin/connectors/${encodeURIComponent(name)}/sync`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        preview: opts?.preview ?? false,
        approve: opts?.approve ?? false,
        ...(opts?.expected_pins !== undefined ? { expected_pins: opts.expected_pins } : {}),
      }),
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
    opts?: RequestOptions,
  ): Promise<ConnectorViewResponse> {
    const q = refresh ? "?refresh=true" : "";
    return this.request(
      `/v1/connectors/${encodeURIComponent(name)}/views/${encodeURIComponent(viewId)}${q}`,
      undefined,
      opts,
    );
  }

  listAppViews(opts?: RequestOptions): Promise<AppViewListResponse> {
    return this.request("/v1/admin/views", undefined, opts);
  }

  renderAppView(
    viewId: string,
    refresh = false,
    opts?: RequestOptions,
  ): Promise<AppViewRenderResponse> {
    const q = refresh ? "?refresh=true" : "";
    return this.request(
      `/v1/admin/views/${encodeURIComponent(viewId)}/render${q}`,
      undefined,
      opts,
    );
  }
}
