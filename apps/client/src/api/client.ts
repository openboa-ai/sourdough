import createClient, { type Client } from "openapi-fetch";
import type { components, paths } from "./schema";
import type {
  AdminOverview,
  AdminStatus,
  ApprovalDecideResponse,
  ApprovalListResponse,
  AppViewListResponse,
  AppViewRenderedBlock,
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
  JsonObject,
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
  ViewLayout,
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
      if (hintOrDetails?.hint !== undefined) this.hint = hintOrDetails.hint;
      if (hintOrDetails?.retryable !== undefined) this.retryable = hintOrDetails.retryable;
      if (hintOrDetails?.retryClass !== undefined) this.retryClass = hintOrDetails.retryClass;
      if (hintOrDetails?.traceId !== undefined) this.traceId = hintOrDetails.traceId;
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

const VIEW_LAYOUT_MAP: Record<string, ViewLayout> = {
  metrics: "metrics",
  table: "table",
  series: "series",
  json: "json",
  markdown: "markdown",
  progress: "progress",
};

const APP_VIEW_SOURCE_KIND_MAP: Record<string, AppViewRenderedBlock["source_kind"]> = {
  connector_view: "connector_view",
  repo_file: "repo_file",
  core_metric: "core_metric",
};

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isActionPayload<T>(value: unknown): value is T {
  return isJsonObject(value);
}

function normalizeViewLayout(raw: string): ViewLayout {
  return VIEW_LAYOUT_MAP[raw] ?? "json";
}

function normalizeSourceKind(raw: string): AppViewRenderedBlock["source_kind"] {
  return APP_VIEW_SOURCE_KIND_MAP[raw] ?? "core_metric";
}

function normalizePresetManifest(
  raw: Schemas["ConnectorPresetManifestResponse"],
): ConnectorPresetManifest {
  return {
    ...raw,
    auth_fields: raw.auth_fields ?? [],
    permission_presets: raw.permission_presets ?? [],
  };
}

function normalizeConnector(raw: Schemas["ConnectorSummaryResponse"]): ConnectorItem {
  return {
    ...raw,
    views: (raw.views ?? []).map((v) => ({
      ...v,
      layout: normalizeViewLayout(v.layout),
    })),
  };
}

function normalizeConnectorView(
  raw: Schemas["ConnectorViewResponse"],
  connectorName: string,
): ConnectorViewResponse {
  return {
    data: raw.data,
    ...(raw.error_hint !== undefined ? { error_hint: raw.error_hint } : {}),
    stale: raw.stale,
    view_id: raw.view_id,
    connector: typeof raw.connector === "string" ? raw.connector : connectorName,
    layout: normalizeViewLayout(raw.layout),
    cached_at_ns: raw.cached_at_ns ?? 0,
  };
}

function normalizeAppViewRender(raw: Schemas["AppViewRenderResponse"]): AppViewRenderResponse {
  return {
    ...raw,
    blocks: (raw.blocks ?? []).map((block) => ({
      ...block,
      layout: normalizeViewLayout(block.layout),
      source_kind: normalizeSourceKind(block.source_kind),
    })),
  };
}

function toRegisterConnectorBody(
  payload: RegisterConnectorPayload,
): Schemas["RegisterConnectorRequest"] {
  const { target_binding, ...rest } = payload;
  return {
    ...rest,
    auth_kind: payload.auth_kind ?? "none",
    inbound_mode: payload.inbound_mode ?? "none",
    ledger_authority: payload.ledger_authority ?? "none",
    override_readiness_gate: payload.override_readiness_gate ?? false,
    ...(target_binding !== undefined
      ? {
          target_binding:
            target_binding === null
              ? null
              : {
                  ...target_binding,
                  account_label: target_binding.account_label ?? "",
                },
        }
      : {}),
  };
}

function isRequestLike(input: RequestInfo | URL): input is Request {
  if (typeof input === "string" || input instanceof URL) return false;
  return (
    typeof input === "object" &&
    input !== null &&
    "url" in input &&
    "headers" in input &&
    typeof input.text === "function"
  );
}

function isHeadersLike(headers: HeadersInit): headers is Headers {
  if (headers instanceof Headers) return true;
  if (Array.isArray(headers)) return false;
  return typeof headers.entries === "function" && typeof headers.get === "function";
}

function headersToRecord(headers?: HeadersInit): Record<string, string> {
  const out: Record<string, string> = {};
  if (!headers) return out;
  const entries: Iterable<[string, string]> = isHeadersLike(headers)
    ? headers.entries()
    : Array.isArray(headers)
      ? headers
      : Object.entries(headers);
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

function readNonEmptyString(obj: JsonObject, key: string): string | undefined {
  const val = obj[key];
  return typeof val === "string" && val.length > 0 ? val : undefined;
}

function parseProblemObject(response: Response, obj: JsonObject): AdminApiError {
  const status = typeof obj.status === "number" ? obj.status : response.status;
  const code = readNonEmptyString(obj, "code") ?? `http_${response.status}`;
  const detail =
    readNonEmptyString(obj, "detail") ??
    readNonEmptyString(obj, "title") ??
    `Request failed with HTTP ${response.status}`;
  const hint = readNonEmptyString(obj, "hint");
  const retryClass = readNonEmptyString(obj, "retry_class");
  const traceId = readNonEmptyString(obj, "trace_id");
  return new AdminApiError(status, code, detail, {
    detail,
    ...(hint !== undefined ? { hint } : {}),
    ...(typeof obj.retryable === "boolean" ? { retryable: obj.retryable } : {}),
    ...(retryClass !== undefined ? { retryClass } : {}),
    ...(traceId !== undefined ? { traceId } : {}),
  });
}

function parseProblemError(response: Response, rawError: unknown): AdminApiError {
  if (isJsonObject(rawError)) {
    return parseProblemObject(response, rawError);
  }
  const trimmed = typeof rawError === "string" ? rawError.trim() : "";
  const detail = trimmed || `Request failed with HTTP ${response.status}`;
  return new AdminApiError(response.status, `http_${response.status}`, detail, { detail });
}

function isTextLikeContentType(contentType: string): boolean {
  const lower = contentType.toLowerCase();
  return (
    !lower ||
    lower.includes("json") ||
    lower.startsWith("text/") ||
    lower.includes("xml") ||
    lower.includes("x-www-form-urlencoded")
  );
}

function hasRequestBody(input: Request, method: string): boolean {
  return method !== "GET" && method !== "HEAD" && input.body !== null;
}

function readRequestBody(input: Request, headers: Record<string, string>): Promise<BodyInit> {
  const contentType = headers["Content-Type"] ?? "";
  return isTextLikeContentType(contentType) ? input.text() : input.arrayBuffer();
}

function normalizeEmptySuccessResponse(res: Response): Response {
  if (res.status === 204) {
    return new Response("{}", {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }
  return res;
}

// Unwrap openapi-fetch's Request into standard (url, init) for dynamic globalThis.fetch
// so both real browsers/Node and standard Vitest fetch stubs receive url, method, body, headers, and signal.
function createRequestFetch(
  signal: AbortSignal,
  tracker: { response: Response | null },
): typeof globalThis.fetch {
  return async (input, init) => {
    if (signal.aborted) {
      throw new DOMException("The operation was aborted.", "AbortError");
    }
    if (isRequestLike(input)) {
      const method = input.method || "GET";
      const mergedHeaders = {
        ...headersToRecord(input.headers),
        ...headersToRecord(init?.headers),
      };
      const body = hasRequestBody(input, method)
        ? await readRequestBody(input, mergedHeaders)
        : undefined;
      if (signal.aborted) {
        throw new DOMException("The operation was aborted.", "AbortError");
      }
      const res = await globalThis.fetch(input.url, {
        method,
        headers: mergedHeaders,
        ...(body !== undefined ? { body } : {}),
        signal,
      });
      tracker.response = res;
      return normalizeEmptySuccessResponse(res);
    }
    const res = await globalThis.fetch(input, { ...init, signal });
    tracker.response = res;
    return normalizeEmptySuccessResponse(res);
  };
}

function mapTransportError(
  err: unknown,
  context: {
    didTimeout: boolean;
    timeoutMs: number;
    callerAborted: boolean;
    seenResponse: Response | null;
  },
): AdminApiError {
  if (err instanceof AdminApiError) return err;
  if (context.didTimeout) {
    return new AdminApiError(
      408,
      "request_timeout",
      `Request timed out after ${context.timeoutMs}ms.`,
      "Check Control Plane responsiveness and retry.",
    );
  }
  if (context.callerAborted || isAbortError(err)) {
    return new AdminApiError(0, "aborted", "Request aborted.");
  }
  if (err instanceof SyntaxError && context.seenResponse !== null) {
    return new AdminApiError(
      context.seenResponse.status,
      "invalid_json",
      "Control Plane returned malformed JSON response.",
      "Verify proxy/server integrity before retrying mutating actions.",
    );
  }
  const message = err instanceof Error ? err.message : "Network request failed.";
  return new AdminApiError(0, "network_error", message);
}

type CallContext = {
  headers: Record<string, string>;
  fetch: typeof globalThis.fetch;
};

type OpenApiResult<T> = {
  data?: T;
  error?: unknown;
  response: Response;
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
    invoke: (ctx: CallContext) => Promise<OpenApiResult<T>>,
    opts?: RequestOptions,
  ): Promise<T> {
    const callerSignal = opts?.signal;
    const timeoutMs = opts?.timeoutMs ?? this.defaultTimeoutMs;
    const { signal, didTimeout, cleanup } = createTimedSignal(timeoutMs, callerSignal);
    const headers = this.buildHeaders(opts);
    const tracker: { response: Response | null } = { response: null };
    const requestFetch = createRequestFetch(signal, tracker);

    try {
      const result = await invoke({ headers, fetch: requestFetch });
      cleanup();
      if (!result.response.ok || result.error !== undefined) {
        throw parseProblemError(result.response, result.error);
      }
      if (result.data === undefined) {
        throw new AdminApiError(
          result.response.status,
          "empty_response",
          `Control Plane returned an empty HTTP ${result.response.status} response.`,
        );
      }
      return result.data;
    } catch (err) {
      cleanup();
      throw mapTransportError(err, {
        didTimeout: didTimeout(),
        timeoutMs,
        callerAborted: Boolean(callerSignal?.aborted),
        seenResponse: tracker.response,
      });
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
          ...(sinceNs !== undefined ? { params: { query: { since_ns: sinceNs } } } : {}),
        }),
      opts,
    );
  }

  ackBoardVisit(ackAtNs?: number, opts?: RequestOptions): Promise<Schemas["BoardAckResponse"]> {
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

  async callAction<T = JsonObject>(
    action: string,
    args: JsonObject = {},
    options?: {
      idempotencyKey?: string;
      dryRun?: boolean;
      signal?: AbortSignal;
      timeoutMs?: number;
      actorId?: string;
    },
  ): Promise<T> {
    const requestOpts: RequestOptions = {
      ...(options?.signal !== undefined ? { signal: options.signal } : {}),
      ...(options?.timeoutMs !== undefined ? { timeoutMs: options.timeoutMs } : {}),
      ...(options?.actorId !== undefined ? { actorId: options.actorId } : {}),
    };
    const res = await this.exec<Schemas["AdminActionCallResponse"]>(
      (ctx) =>
        this.raw.POST("/v1/admin/actions/call", {
          ...ctx,
          body: {
            action,
            args,
            ...(options?.idempotencyKey !== undefined
              ? { idempotency_key: options.idempotencyKey }
              : {}),
            dry_run: options?.dryRun ?? false,
          },
        }),
      requestOpts,
    );
    if (!isActionPayload<T>(res.data)) {
      throw new AdminApiError(
        502,
        "invalid_action_response",
        `Action '${action}' returned an invalid response payload.`,
      );
    }
    return res.data;
  }

  actionCall<T = JsonObject>(
    action: string,
    args: JsonObject = {},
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
      team: NonNullable<Schemas["BootstrapRequestBody"]["team"]>;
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
            ...(payload.repo_files_b64 !== undefined
              ? { repo_files_b64: payload.repo_files_b64 }
              : {}),
            start: payload.start ?? false,
            ...(payload.kickoff_message !== undefined
              ? { kickoff_message: payload.kickoff_message }
              : {}),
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
          body: {
            ...payload,
            override_readiness_gate: payload.override_readiness_gate ?? false,
          },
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
            ...(payload.expected_blob_sha !== undefined
              ? { expected_blob_sha: payload.expected_blob_sha }
              : {}),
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
    const args: { window_days: number; agent_id?: string } = { window_days: windowDays };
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
          ...(prefix ? { params: { query: { prefix } } } : {}),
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

  async listConnectorCatalog(
    opts?: RequestOptions,
  ): Promise<{ adapters: ConnectorCatalogEntry[]; presets?: ConnectorPresetManifest[] }> {
    const res = await this.exec((ctx) => this.raw.GET("/v1/admin/connectors/catalog", ctx), opts);
    return {
      adapters: res.adapters ?? [],
      ...(res.presets !== undefined ? { presets: res.presets.map(normalizePresetManifest) } : {}),
    };
  }

  async listConnectors(opts?: RequestOptions): Promise<{ connectors: ConnectorItem[] }> {
    const res = await this.exec((ctx) => this.raw.GET("/v1/admin/connectors", ctx), opts);
    return {
      connectors: (res.connectors ?? []).map(normalizeConnector),
    };
  }

  registerConnector(
    payload: RegisterConnectorPayload,
    opts?: RequestOptions,
  ): Promise<Schemas["ConnectorRegistrationResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.POST("/v1/admin/connectors", {
          ...ctx,
          body: toRegisterConnectorBody(payload),
        }),
      opts,
    );
  }

  patchConnector(
    name: string,
    payload: ConnectorPatchPayload,
    opts?: RequestOptions,
  ): Promise<Schemas["ConnectorPatchResponse"]> {
    return this.exec(
      (ctx) =>
        this.raw.PATCH("/v1/admin/connectors/{name}", {
          ...ctx,
          params: { path: { name } },
          body: {
            ...payload,
            override_readiness_gate: payload.override_readiness_gate ?? false,
          },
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

  async fetchConnectorView(
    name: string,
    viewId: string,
    refresh = false,
    opts?: RequestOptions,
  ): Promise<ConnectorViewResponse> {
    const res = await this.exec(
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
    return normalizeConnectorView(res, name);
  }

  listAppViews(opts?: RequestOptions): Promise<AppViewListResponse> {
    return this.exec((ctx) => this.raw.GET("/v1/admin/views", ctx), opts);
  }

  async renderAppView(
    viewId: string,
    refresh = false,
    opts?: RequestOptions,
  ): Promise<AppViewRenderResponse> {
    const res = await this.exec(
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
    return normalizeAppViewRender(res);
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
