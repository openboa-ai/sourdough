import createClient, { type Client } from "openapi-fetch";
import type { components, paths } from "./schema";
import type {
  AdminOverview,
  AdminStatus,
  ApprovalDecideResponse,
  ApprovalListResponse,
  AppViewListResponse,
  AppViewRenderResponse,
  AssignReadinessFixResponseDto,
  BoardDigest,
  BriefingItem,
  CompanyReadinessReportDto,
  CompanyScorecardResponse,
  ConfigPatchPayload,
  ConfigSnapshot,
  ConnectorCatalogEntry,
  ConnectorItem,
  ConnectorPatchPayload,
  ConnectorPresetManifest,
  ConnectorViewResponse,
  InboxItem,
  OperationalSignalItem,
  OperationalSignalListResponse,
  RegisterConnectorPayload,
  RepoBranchItem,
  RepoCommitItem,
  RepoFileContent,
  RepoFileEntry,
  RepoFileWriteResponse,
  ShiftItem,
  ShiftTranscript,
} from "./types";

type Schemas = components["schemas"];

export const DEFAULT_REQUEST_TIMEOUT_MS = 15_000;

export interface RequestOptions {
  signal?: AbortSignal;
  timeoutMs?: number;
  actorId?: string;
}

export interface AdminApiErrorDetails {
  detail?: string;
  hint?: string;
  retryable?: boolean;
  retryClass?: string;
  traceId?: string;
}

export class AdminApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly detail: string;
  readonly hint?: string;
  readonly retryable?: boolean;
  readonly retryClass?: string;
  readonly traceId?: string;

  constructor(
    status: number,
    code: string,
    message: string,
    hintOrDetails?: string | AdminApiErrorDetails,
  ) {
    super(message);
    this.name = "AdminApiError";
    this.status = status;
    this.code = code;
    if (typeof hintOrDetails === "string") {
      this.detail = message;
      this.hint = hintOrDetails;
    } else {
      this.detail = hintOrDetails?.detail ?? message;
      this.hint = hintOrDetails?.hint;
      this.retryable = hintOrDetails?.retryable;
      this.retryClass = hintOrDetails?.retryClass;
      this.traceId = hintOrDetails?.traceId;
    }
  }
}

export function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof AdminApiError && err.code === "aborted") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

const CANONICAL_HEADER_NAMES: Record<string, string> = {
  accept: "Accept",
  authorization: "Authorization",
  "content-type": "Content-Type",
  "x-sourdough-actor": "X-Sourdough-Actor",
};

function isRequestLike(input: RequestInfo | URL): input is Request {
  return (
    typeof input === "object" &&
    input !== null &&
    !(input instanceof URL) &&
    "url" in input &&
    "headers" in input &&
    typeof (input as Request).text === "function"
  );
}

function headersToRecord(headers?: HeadersInit): Record<string, string> {
  const out: Record<string, string> = {};
  if (!headers) return out;
  let entries: Iterable<[string, string]>;
  if (
    typeof (headers as Headers).entries === "function" &&
    typeof (headers as Headers).get === "function"
  ) {
    entries = (headers as Headers).entries();
  } else if (Array.isArray(headers)) {
    entries = headers;
  } else {
    entries = Object.entries(headers);
  }
  for (const [key, value] of entries) {
    const canonical = CANONICAL_HEADER_NAMES[key.toLowerCase()] ?? key;
    out[canonical] = value;
  }
  return out;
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

function parseProblemError(response: Response, rawError: unknown): AdminApiError {
  if (rawError && typeof rawError === "object") {
    const obj = rawError as Record<string, unknown>;
    const status = typeof obj.status === "number" ? obj.status : response.status;
    const code = typeof obj.code === "string" && obj.code ? obj.code : `http_${response.status}`;
    const detail =
      typeof obj.detail === "string" && obj.detail
        ? obj.detail
        : typeof obj.title === "string" && obj.title
          ? obj.title
          : `Request failed with HTTP ${response.status}`;
    return new AdminApiError(status, code, detail, {
      detail,
      hint: typeof obj.hint === "string" && obj.hint ? obj.hint : undefined,
      retryable: typeof obj.retryable === "boolean" ? obj.retryable : undefined,
      retryClass:
        typeof obj.retry_class === "string" && obj.retry_class ? obj.retry_class : undefined,
      traceId: typeof obj.trace_id === "string" && obj.trace_id ? obj.trace_id : undefined,
    });
  }
  const detail =
    typeof rawError === "string" && rawError.trim()
      ? rawError.trim()
      : `Request failed with HTTP ${response.status}`;
  return new AdminApiError(response.status, `http_${response.status}`, detail, { detail });
}

type CallContext = {
  headers: Record<string, string>;
  fetch: typeof globalThis.fetch;
};

export class SourdoughAdminClient {
  readonly baseUrl: string;
  private readonly token: string;
  private readonly defaultTimeoutMs: number;
  private readonly actorId: string;
  readonly raw: Client<paths>;

  constructor(
    baseUrl: string,
    token = "",
    defaultTimeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
    actorId = "",
  ) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.token = token.trim();
    this.defaultTimeoutMs = defaultTimeoutMs;
    this.actorId = actorId.trim();
    this.raw = createClient<paths>({
      baseUrl: this.baseUrl,
      headers: this.buildHeaders(),
      fetch: (...args) => globalThis.fetch(...args),
    });
  }

  private buildHeaders(opts?: RequestOptions): Record<string, string> {
    const out: Record<string, string> = { Accept: "application/json" };
    if (this.token) {
      out.Authorization = `Bearer ${this.token}`;
    }
    const actor = (opts?.actorId ?? this.actorId).trim();
    if (actor) {
      out["X-Sourdough-Actor"] = actor;
    }
    return out;
  }

  private async exec<T>(
    invoke: (ctx: CallContext) => Promise<{
      data?: unknown;
      error?: unknown;
      response: Response;
    }>,
    opts?: RequestOptions,
  ): Promise<T> {
    const callerSignal = opts?.signal;
    const timeoutMs = opts?.timeoutMs ?? this.defaultTimeoutMs;
    const { signal, didTimeout, cleanup } = createTimedSignal(timeoutMs, callerSignal);
    const headers = this.buildHeaders(opts);
    let seenResponse: Response | null = null;

    // Unwrap openapi-fetch's Request into standard (url, init) for dynamic globalThis.fetch
    // so both real browsers/Node and standard Vitest fetch stubs receive url, method, body, headers, and signal.
    const requestFetch: typeof globalThis.fetch = async (input, init) => {
      if (signal.aborted) {
        throw new DOMException("The operation was aborted.", "AbortError");
      }
      if (isRequestLike(input)) {
        const method = input.method || "GET";
        const mergedHeaders = {
          ...headersToRecord(input.headers),
          ...headersToRecord(init?.headers),
        };
        let body: BodyInit | undefined;
        if (method !== "GET" && method !== "HEAD" && input.body !== null) {
          const contentType = (mergedHeaders["Content-Type"] ?? "").toLowerCase();
          const isTextLike =
            !contentType ||
            contentType.includes("json") ||
            contentType.startsWith("text/") ||
            contentType.includes("xml") ||
            contentType.includes("x-www-form-urlencoded");
          body = isTextLike ? await input.text() : await input.arrayBuffer();
        }
        const res = await globalThis.fetch(input.url, {
          method,
          headers: mergedHeaders,
          ...(body !== undefined ? { body } : {}),
          signal,
        });
        seenResponse = res;
        return res;
      }
      const res = await globalThis.fetch(input, { ...init, signal });
      seenResponse = res;
      return res;
    };

    try {
      const result = await invoke({ headers, fetch: requestFetch });
      cleanup();
      if (!result.response.ok) {
        throw parseProblemError(result.response, result.error);
      }
      if (result.data === undefined) {
        return {} as T;
      }
      return result.data as T;
    } catch (err) {
      cleanup();
      if (err instanceof AdminApiError) throw err;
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
      if (err instanceof SyntaxError && seenResponse !== null) {
        throw new AdminApiError(
          (seenResponse as Response).status,
          "invalid_json",
          "Control Plane returned malformed JSON response.",
          "Verify proxy/server integrity before retrying mutating actions.",
        );
      }
      const message = err instanceof Error ? err.message : "Network request failed.";
      throw new AdminApiError(0, "network_error", message);
    }
  }

  health(opts?: RequestOptions): Promise<Schemas["HealthStatusResponse"]> {
    return this.exec((ctx) => this.raw.GET("/healthz", ctx), opts);
  }

  status(opts?: RequestOptions): Promise<AdminStatus> {
    return this.exec((ctx) => this.raw.GET("/v1/admin/status", ctx), opts);
  }

  getOverview(opts?: RequestOptions): Promise<AdminOverview> {
    return this.exec((ctx) => this.raw.GET("/v1/admin/overview", ctx), opts);
  }

  getDigest(sinceNs?: number, opts?: RequestOptions): Promise<BoardDigest> {
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/digest", {
          ...ctx,
          params: sinceNs !== undefined ? { query: { since_ns: sinceNs } } : undefined,
        }),
      opts,
    );
  }

  ackBoardVisit(
    ackAtNs?: number,
    opts?: RequestOptions,
  ): Promise<Schemas["BoardAckResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/board/ack", {
          ...ctx,
          body: ackAtNs !== undefined ? { ack_at_ns: ackAtNs } : {},
        }),
      opts,
    );
  }

  approveWork(
    workId: string,
    expectedVersion: number,
    title = "",
    opts?: RequestOptions,
  ): Promise<Schemas["WorkApprovalResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/work/{work_id}/approve", {
          ...ctx,
          params: { path: { work_id: workId } },
          body: { expected_version: expectedVersion, title },
        }),
      opts,
    );
  }

  async callAction<T = Record<string, unknown>>(
    action: string,
    args: Record<string, unknown> = {},
    options?: {
      idempotencyKey?: string;
      dryRun?: boolean;
      signal?: AbortSignal;
      timeoutMs?: number;
      actorId?: string;
    },
  ): Promise<T> {
    const res = await this.exec<Schemas["AdminActionCallResponse"]>(
      (ctx) =>
        this.raw.POST("/v1/admin/actions/call", {
          ...ctx,
          body: {
            action,
            args,
            idempotency_key: options?.idempotencyKey,
            dry_run: options?.dryRun ?? false,
          },
        }),
      { signal: options?.signal, timeoutMs: options?.timeoutMs, actorId: options?.actorId },
    );
    return res.data as T;
  }

  actionCall<T = Record<string, unknown>>(
    action: string,
    args: Record<string, unknown> = {},
    options?: {
      idempotencyKey?: string;
      dryRun?: boolean;
      signal?: AbortSignal;
      timeoutMs?: number;
      actorId?: string;
    },
  ): Promise<T> {
    return this.callAction<T>(action, args, options);
  }

  bootstrap(
    payload: {
      team: Record<string, unknown>;
      repo_files_b64?: Record<string, string>;
      start?: boolean;
      kickoff_message?: string;
    },
    opts?: RequestOptions,
  ): Promise<Schemas["BootstrapResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/bootstrap", {
          ...ctx,
          body: {
            team: payload.team,
            repo_files_b64: payload.repo_files_b64,
            start: payload.start ?? false,
            kickoff_message: payload.kickoff_message,
          },
        }),
      opts,
    );
  }

  engagePause(
    scope: string,
    reason: string,
    opts?: RequestOptions,
  ): Promise<Schemas["PauseEngageResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/pause", {
          ...ctx,
          body: { scope, reason },
        }),
      opts,
    );
  }

  resumePause(scope: string, opts?: RequestOptions): Promise<Schemas["PauseResumeResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.DELETE("/v1/admin/pause/{scope}", {
          ...ctx,
          params: { path: { scope } },
        }),
      opts,
    );
  }

  getConfig(opts?: RequestOptions): Promise<ConfigSnapshot> {
    return this.exec((ctx) => this.raw.GET("/v1/admin/config", ctx), opts);
  }

  patchConfig(
    payload: ConfigPatchPayload,
    opts?: RequestOptions,
  ): Promise<Schemas["ConfigPatchResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.PATCH("/v1/admin/config", {
          ...ctx,
          body: payload as Schemas["ConfigPatchRequest"],
        }),
      opts,
    );
  }

  exportBundle(opts?: RequestOptions): Promise<Schemas["ExportBundleResponse"]> {
    return this.exec((ctx) => this.raw.POST("/v1/admin/export", ctx), opts);
  }

  listRepoFiles(
    ref = "main",
    prefix = "",
    opts?: RequestOptions,
  ): Promise<{ files: RepoFileEntry[] }> {
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/repos/files", {
          ...ctx,
          params: { query: { ref, prefix } },
        }),
      opts,
    );
  }

  readRepoFile(path: string, ref = "main", opts?: RequestOptions): Promise<RepoFileContent> {
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/repos/file", {
          ...ctx,
          params: { query: { path, ref } },
        }),
      opts,
    );
  }

  writeRepoFile(
    payload: {
      path: string;
      content: string;
      expected_blob_sha?: string;
      message?: string;
    },
    opts?: RequestOptions,
  ): Promise<RepoFileWriteResponse> {
    return this.exec(
      (ctx) =>
        this.raw.PUT("/v1/admin/repos/file", {
          ...ctx,
          body: {
            path: payload.path,
            content: payload.content,
            expected_blob_sha: payload.expected_blob_sha,
            message: payload.message ?? "",
          },
        }),
      opts,
    );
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
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/repos/log", {
          ...ctx,
          params: { query: { ref, path, limit } },
        }),
      opts,
    );
  }

  listRepoBranches(
    prefix = "",
    opts?: RequestOptions,
  ): Promise<{ prefix: string; branches: RepoBranchItem[] }> {
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/repos/branches", {
          ...ctx,
          params: prefix ? { query: { prefix } } : undefined,
        }),
      opts,
    );
  }

  diffRepo(
    base: string,
    head: string,
    path = "",
    opts?: RequestOptions,
  ): Promise<Schemas["RepoDiffResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/repos/diff", {
          ...ctx,
          params: { query: { base, head, path } },
        }),
      opts,
    );
  }

  rollbackAgentRepo(
    agentId: string,
    targetSha: string,
    reason: string,
    opts?: RequestOptions,
  ): Promise<Schemas["RepoRollbackResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/repos/agents/{agent_id}/rollback", {
          ...ctx,
          params: { path: { agent_id: agentId } },
          body: { target_sha: targetSha, reason },
        }),
      opts,
    );
  }

  listBriefings(
    opts?: {
      cursor?: string;
      limit?: number;
      sinceNs?: number;
    } & RequestOptions,
  ): Promise<{ briefings: BriefingItem[]; next_cursor?: string | null }> {
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/briefings", {
          ...ctx,
          params: {
            query: {
              limit: opts?.limit ?? 20,
              ...(opts?.cursor ? { cursor: opts.cursor } : {}),
              ...(opts?.sinceNs !== undefined ? { since_ns: opts.sinceNs } : {}),
            },
          },
        }),
      opts,
    );
  }

  listShifts(
    agentId?: string,
    limit = 30,
    opts?: { status?: string; cursor?: string } & RequestOptions,
  ): Promise<{ shifts: ShiftItem[]; next_cursor?: string | null }> {
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/shifts", {
          ...ctx,
          params: {
            query: {
              limit,
              ...(agentId ? { agent_id: agentId } : {}),
              ...(opts?.status ? { status: opts.status } : {}),
              ...(opts?.cursor ? { cursor: opts.cursor } : {}),
            },
          },
        }),
      opts,
    );
  }

  getShiftTranscript(shiftId: string, opts?: RequestOptions): Promise<ShiftTranscript> {
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/shifts/{shift_id}/transcript", {
          ...ctx,
          params: { path: { shift_id: shiftId } },
        }),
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
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/inbox", {
          ...ctx,
          params: {
            query: {
              limit: opts?.limit ?? 100,
              ...(opts?.agentId ? { agent_id: opts.agentId } : {}),
              ...(opts?.state ? { state: opts.state } : {}),
            },
          },
        }),
      opts,
    );
  }

  retryInbox(itemId: string, opts?: RequestOptions): Promise<Schemas["InboxActionResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/inbox/{item_id}/retry", {
          ...ctx,
          params: { path: { item_id: itemId } },
        }),
      opts,
    );
  }

  cancelInbox(itemId: string, opts?: RequestOptions): Promise<Schemas["InboxActionResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/inbox/{item_id}/cancel", {
          ...ctx,
          params: { path: { item_id: itemId } },
        }),
      opts,
    );
  }

  resolveOutbox(
    outboxId: string,
    outcome: "succeeded" | "failed",
    reason = "",
    opts?: RequestOptions,
  ): Promise<Schemas["OutboxResolveResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/outbox/{outbox_id}/resolve", {
          ...ctx,
          params: { path: { outbox_id: outboxId } },
          body: { outcome, reason },
        }),
      opts,
    );
  }

  steerAgent(
    agentId: string,
    mode: "follow_up" | "interrupt_redirect",
    message: string,
    opts?: RequestOptions,
  ): Promise<Schemas["AgentSteerResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/agents/{agent_id}/steer", {
          ...ctx,
          params: { path: { agent_id: agentId } },
          body: { mode, message },
        }),
      opts,
    );
  }

  listConnectorCatalog(
    opts?: RequestOptions,
  ): Promise<{ adapters: ConnectorCatalogEntry[]; presets?: ConnectorPresetManifest[] }> {
    return this.exec((ctx) => this.raw.GET("/v1/admin/connectors/catalog", ctx), opts);
  }

  listConnectors(opts?: RequestOptions): Promise<{ connectors: ConnectorItem[] }> {
    return this.exec((ctx) => this.raw.GET("/v1/admin/connectors", ctx), opts);
  }

  registerConnector(
    payload: RegisterConnectorPayload | Record<string, unknown>,
    opts?: RequestOptions,
  ): Promise<Schemas["ConnectorRegistrationResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/connectors", {
          ...ctx,
          body: payload as Schemas["RegisterConnectorRequest"],
        }),
      opts,
    );
  }

  patchConnector(
    name: string,
    payload: ConnectorPatchPayload | Record<string, unknown>,
    opts?: RequestOptions,
  ): Promise<Schemas["ConnectorPatchResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.PATCH("/v1/admin/connectors/{name}", {
          ...ctx,
          params: { path: { name } },
          body: payload as Schemas["ConnectorPatchRequest"],
        }),
      opts,
    );
  }

  putSecret(
    key: string,
    value: string,
    allowEphemeral = false,
    opts?: RequestOptions,
  ): Promise<Schemas["SecretPutResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.PUT("/v1/admin/secrets/{key}", {
          ...ctx,
          params: { path: { key } },
          body: { value, allow_ephemeral: allowEphemeral },
        }),
      opts,
    );
  }

  deleteSecret(key: string, opts?: RequestOptions): Promise<Schemas["SecretDeleteResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.DELETE("/v1/admin/secrets/{key}", {
          ...ctx,
          params: { path: { key } },
        }),
      opts,
    );
  }

  startConnectorOauth(
    name: string,
    redirectUri?: string,
    opts?: RequestOptions,
  ): Promise<Schemas["OAuthStartResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/connectors/{name}/oauth/start", {
          ...ctx,
          params: { path: { name } },
          body: redirectUri ? { redirect_uri: redirectUri } : {},
        }),
      opts,
    );
  }

  callbackConnectorOauth(
    name: string,
    payload: { code: string; state: string; redirect_uri?: string },
    opts?: RequestOptions,
  ): Promise<Schemas["OAuthCallbackResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/connectors/{name}/oauth/callback", {
          ...ctx,
          params: { path: { name } },
          body: payload,
        }),
      opts,
    );
  }

  callbackConnectorOauthByState(
    payload: { code: string; state: string; redirect_uri?: string },
    opts?: RequestOptions,
  ): Promise<Schemas["OAuthCallbackResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/connectors/oauth/callback", {
          ...ctx,
          body: payload,
        }),
      opts,
    );
  }

  syncConnector(
    name: string,
    opts?: {
      preview?: boolean;
      approve?: boolean;
      expected_pins?: Record<string, string>;
    } & RequestOptions,
  ): Promise<Schemas["ConnectorSyncResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/connectors/{name}/sync", {
          ...ctx,
          params: { path: { name } },
          body: {
            preview: opts?.preview ?? false,
            approve: opts?.approve ?? false,
            ...(opts?.expected_pins !== undefined ? { expected_pins: opts.expected_pins } : {}),
          },
        }),
      opts,
    );
  }

  testConnector(name: string, opts?: RequestOptions): Promise<Schemas["ConnectorTestResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/connectors/{name}/test", {
          ...ctx,
          params: { path: { name } },
        }),
      opts,
    );
  }

  reconcileConnector(
    name: string,
    idempotencyKey: string,
    opts?: RequestOptions,
  ): Promise<Schemas["ConnectorReconcileResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/connectors/{name}/reconcile", {
          ...ctx,
          params: { path: { name } },
          body: { idempotency_key: idempotencyKey },
        }),
      opts,
    );
  }

  deleteConnector(
    name: string,
    opts?: RequestOptions,
  ): Promise<Schemas["ConnectorDeleteResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.DELETE("/v1/admin/connectors/{name}", {
          ...ctx,
          params: { path: { name } },
        }),
      opts,
    );
  }

  fetchConnectorView(
    name: string,
    viewId: string,
    refresh = false,
    opts?: RequestOptions,
  ): Promise<ConnectorViewResponse> {
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/connectors/{name}/views/{view_id}", {
          ...ctx,
          params: {
            path: { name, view_id: viewId },
            ...(refresh ? { query: { refresh: true } } : {}),
          },
        }),
      opts,
    );
  }

  listAppViews(opts?: RequestOptions): Promise<AppViewListResponse> {
    return this.exec((ctx) => this.raw.GET("/v1/admin/views", ctx), opts);
  }

  renderAppView(
    viewId: string,
    refresh = false,
    opts?: RequestOptions,
  ): Promise<AppViewRenderResponse> {
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/views/{view_id}/render", {
          ...ctx,
          params: {
            path: { view_id: viewId },
            ...(refresh ? { query: { refresh: true } } : {}),
          },
        }),
      opts,
    );
  }

  getReadiness(
    opts?: { persistReport?: boolean; includeCustom?: boolean } & RequestOptions,
  ): Promise<CompanyReadinessReportDto> {
    const query: { persist_report?: boolean; include_custom?: boolean } = {};
    if (opts?.persistReport !== undefined) query.persist_report = opts.persistReport;
    if (opts?.includeCustom !== undefined) query.include_custom = opts.includeCustom;
    const hasQuery = Object.keys(query).length > 0;
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/readiness", {
          ...ctx,
          ...(hasQuery ? { params: { query } } : {}),
        }),
      opts,
    );
  }

  assignReadinessFix(
    checkId: string,
    opts?: { assigneeId?: string } & RequestOptions,
  ): Promise<AssignReadinessFixResponseDto> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/readiness/assign-fix", {
          ...ctx,
          body: {
            check_id: checkId,
            ...(opts?.assigneeId !== undefined ? { assignee_id: opts.assigneeId } : {}),
          },
        }),
      opts,
    );
  }

  listSignals(
    params?: {
      status?: string;
      category?: string;
      severity?: string;
      limit?: number;
    },
    opts?: RequestOptions,
  ): Promise<OperationalSignalListResponse> {
    const query: {
      status?: string;
      category?: string;
      severity?: string;
      limit?: number;
    } = {};
    if (params?.status) query.status = params.status;
    if (params?.category) query.category = params.category;
    if (params?.severity) query.severity = params.severity;
    if (params?.limit !== undefined) query.limit = params.limit;
    const hasQuery = Object.keys(query).length > 0;
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/signals", {
          ...ctx,
          ...(hasQuery ? { params: { query } } : {}),
        }),
      opts,
    );
  }

  ackSignal(signalId: string, opts?: RequestOptions): Promise<OperationalSignalItem> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/signals/{signal_id}/ack", {
          ...ctx,
          params: { path: { signal_id: signalId } },
        }),
      opts,
    );
  }

  resolveSignal(
    signalId: string,
    note = "",
    opts?: RequestOptions,
  ): Promise<OperationalSignalItem> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/signals/{signal_id}/resolve", {
          ...ctx,
          params: { path: { signal_id: signalId } },
          body: { note },
        }),
      opts,
    );
  }

  listApprovals(
    params?: {
      status?: string;
      requesterId?: string;
      workId?: string;
      limit?: number;
    },
    opts?: RequestOptions,
  ): Promise<ApprovalListResponse> {
    const query: {
      status?: string;
      requester_id?: string;
      work_id?: string;
      limit?: number;
    } = {};
    if (params?.status) query.status = params.status;
    if (params?.requesterId) query.requester_id = params.requesterId;
    if (params?.workId) query.work_id = params.workId;
    if (params?.limit !== undefined) query.limit = params.limit;
    const hasQuery = Object.keys(query).length > 0;
    return this.exec(
      (ctx) =>
        this.raw.GET("/v1/admin/approvals", {
          ...ctx,
          ...(hasQuery ? { params: { query } } : {}),
        }),
      opts,
    );
  }

  decideApproval(
    approvalId: string,
    decision: "approve" | "reject",
    note = "",
    opts?: RequestOptions,
  ): Promise<ApprovalDecideResponse> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/approvals/{approval_id}/decide", {
          ...ctx,
          params: { path: { approval_id: approvalId } },
          body: { decision, note },
        }),
      opts,
    );
  }
}
