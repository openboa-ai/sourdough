import {
  buildCanonicalHttpPayload,
  createWebAuthnStepUpAssertion,
  type DeviceKeyIdentity,
  getOrCreateDeviceIdentity,
  getOrEnrollBrowserStepUpCredential,
  randomNonceB64u,
  type StepUpAssertionProvider,
  type StepUpCredentialEnrollment,
  type StepUpEnrollmentProvider,
  sha256Hex,
} from "./crypto";
import {
  buildProposalsQuery,
  parseBriefing,
  parseCompanySummary,
  parseErrorBody,
  parseProposalItem,
} from "./parsers";
import {
  type AgentItem,
  type ApiErrorBody,
  type AuditItem,
  type BriefingResponse,
  type CompanyPolicyDto,
  type CompanySummary,
  type ConnectorItem,
  type DeviceItem,
  type ExternalActionItem,
  isPlainObject,
  type JsonObject,
  type MemberItem,
  type PolicyEnvelope,
  type ProposalItem,
  type ProposalPage,
  readBool,
  readNumber,
  readObjectList,
  readOptNumber,
  readOptString,
  readString,
  readStringList,
  type SecretItem,
  type SessionEventItem,
  type SessionItem,
  type TaskItem,
  type TriggerItem,
  type WorkspaceFileData,
  type WorkspaceSearchHit,
  type WorkspaceTreeEntry,
} from "./types";

export class SovereignApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryable: boolean;
  readonly remediation: string | null;
  readonly traceId: string;

  constructor(status: number, body: ApiErrorBody) {
    super(body.message);
    this.name = "SovereignApiError";
    this.status = status;
    this.code = body.code;
    this.retryable = body.retryable;
    this.remediation = body.remediation;
    this.traceId = body.trace_id;
  }
}

export interface SignedClientConfig {
  readonly baseUrl: string;
  readonly identity?: DeviceKeyIdentity;
  readonly stepUpProvider?: StepUpAssertionProvider;
  readonly stepUpEnrollmentProvider?: StepUpEnrollmentProvider;
}

export class SovereignApiClient {
  private readonly baseUrl: string;
  private readonly customIdentity: DeviceKeyIdentity | undefined;
  private readonly stepUpProvider: StepUpAssertionProvider;
  private readonly stepUpEnrollmentProvider: StepUpEnrollmentProvider;

  constructor(config: SignedClientConfig) {
    this.baseUrl = config.baseUrl.replace(/\/+$/, "");
    this.customIdentity = config.identity;
    this.stepUpProvider =
      config.stepUpProvider ??
      (async ({ canonicalDigestSha256 }) => createWebAuthnStepUpAssertion(canonicalDigestSha256));
    this.stepUpEnrollmentProvider =
      config.stepUpEnrollmentProvider ?? getOrEnrollBrowserStepUpCredential;
  }

  private async resolveStepUpEnrollment(
    transportPublicKeyB64u: string,
  ): Promise<StepUpCredentialEnrollment> {
    return this.stepUpEnrollmentProvider(transportPublicKeyB64u);
  }

  private async resolveIdentity(): Promise<DeviceKeyIdentity> {
    if (this.customIdentity !== undefined) return this.customIdentity;
    return getOrCreateDeviceIdentity();
  }

  private async signedHeaders(params: {
    readonly scope: string;
    readonly method: string;
    readonly pathAndQuery: string;
    readonly bodyText: string;
    readonly extra?: Readonly<Record<string, string>>;
  }): Promise<Record<string, string>> {
    const id = await this.resolveIdentity();
    const ts = String(Math.floor(Date.now() / 1000));
    const nonce = randomNonceB64u(16);
    const bodyHash = await sha256Hex(params.bodyText);
    const frame = buildCanonicalHttpPayload({
      scope: params.scope,
      method: params.method,
      pathAndQuery: params.pathAndQuery,
      timestampS: ts,
      nonce,
      bodySha256: bodyHash,
    });
    const sig = await id.signBytes(frame);
    return {
      "X-Sourdough-Key-Fingerprint": id.fingerprintSha256,
      "X-Sourdough-Timestamp": ts,
      "X-Sourdough-Nonce": nonce,
      "X-Sourdough-Signature": sig,
      ...(params.extra ?? {}),
    };
  }

  private async requestStepUpChallenge(params: {
    readonly companyId: string;
    readonly method: string;
    readonly pathAndQuery: string;
    readonly bodySha256: string;
    readonly confirmSlugHeader: string;
  }): Promise<{ readonly challengeId: string; readonly canonicalDigestSha256: string }> {
    const raw = await this.executeJsonRequest({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${params.companyId}/auth/challenge`,
      scope: params.companyId,
      body: {
        method: params.method.toUpperCase(),
        path_and_query: params.pathAndQuery,
        body_sha256: params.bodySha256,
        confirm_slug_header: params.confirmSlugHeader,
      },
    });
    const challengeId = readString(raw, "challenge_id");
    const canonicalDigestSha256 = readString(raw, "canonical_digest_sha256");
    if (!challengeId || !canonicalDigestSha256) {
      throw new SovereignApiError(500, {
        code: "invalid_step_up_challenge",
        message: "Server returned an incomplete step-up challenge.",
        retryable: false,
        remediation: null,
        trace_id: "",
      });
    }
    return { challengeId, canonicalDigestSha256 };
  }

  private async executeJsonRequest(params: {
    readonly method: string;
    readonly pathAndQuery: string;
    readonly scope: string;
    readonly body?: JsonObject;
    readonly headers?: Readonly<Record<string, string>>;
    readonly signal?: AbortSignal;
  }): Promise<JsonObject> {
    const bodyText = params.body !== undefined ? JSON.stringify(params.body) : "";
    const extra: Record<string, string> = { ...(params.headers ?? {}) };
    if (params.body !== undefined) {
      extra["Content-Type"] = "application/json";
    }
    const hdrs = await this.signedHeaders({
      scope: params.scope,
      method: params.method,
      pathAndQuery: params.pathAndQuery,
      bodyText,
      extra,
    });
    const init: RequestInit = {
      method: params.method.toUpperCase(),
      headers: hdrs,
      ...(params.body !== undefined ? { body: bodyText } : {}),
      ...(params.signal !== undefined ? { signal: params.signal } : {}),
    };
    const resp = await fetch(`${this.baseUrl}${params.pathAndQuery}`, init);
    const text = await resp.text();
    let parsed: unknown = {};
    if (text.trim().length > 0) {
      try {
        parsed = JSON.parse(text);
      } catch {
        parsed = { raw: text };
      }
    }
    if (!resp.ok) {
      throw new SovereignApiError(resp.status, parseErrorBody(parsed, resp.status));
    }
    return isPlainObject(parsed) ? parsed : {};
  }

  private async requestJson(params: {
    readonly method: string;
    readonly pathAndQuery: string;
    readonly scope: string;
    readonly body?: JsonObject;
    readonly headers?: Readonly<Record<string, string>>;
    readonly signal?: AbortSignal;
    readonly allowStepUp?: boolean;
  }): Promise<JsonObject> {
    try {
      return await this.executeJsonRequest(params);
    } catch (err: unknown) {
      const canNegotiate =
        (params.allowStepUp ?? false) &&
        params.scope !== "host" &&
        err instanceof SovereignApiError &&
        err.status === 403 &&
        err.code === "step_up_required";
      if (!canNegotiate) {
        throw err;
      }
      const bodyText = params.body !== undefined ? JSON.stringify(params.body) : "";
      const bodySha = await sha256Hex(bodyText);
      const confirmSlug = params.headers?.["X-Confirm-Company-Slug"] ?? "";
      const challenge = await this.requestStepUpChallenge({
        companyId: params.scope,
        method: params.method,
        pathAndQuery: params.pathAndQuery,
        bodySha256: bodySha,
        confirmSlugHeader: confirmSlug,
      });
      const assertion = await this.stepUpProvider({
        companyId: params.scope,
        challengeId: challenge.challengeId,
        canonicalDigestSha256: challenge.canonicalDigestSha256,
      });
      return this.executeJsonRequest({
        ...params,
        headers: {
          ...(params.headers ?? {}),
          "X-Sourdough-Step-Up-Challenge": challenge.challengeId,
          "X-Sourdough-Step-Up-Assertion": assertion,
        },
      });
    }
  }

  async redeemBootstrapToken(token: string, deviceName = "Local Browser"): Promise<void> {
    const id = await this.resolveIdentity();
    const stepUp = await this.resolveStepUpEnrollment(id.publicKeyB64u);
    const resp = await fetch(`${this.baseUrl}/api/v1/host/bootstrap-pair`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        token,
        device_name: deviceName,
        device_public_key_ed25519: id.publicKeyB64u,
        step_up_credential_kind: stepUp.kind,
        ...(stepUp.credentialId !== null ? { step_up_credential_id: stepUp.credentialId } : {}),
        ...(stepUp.publicKeyCoseB64u !== null
          ? { step_up_public_key_cose: stepUp.publicKeyCoseB64u }
          : {}),
      }),
    });
    if (!resp.ok) {
      const parsed: unknown = await resp.json().catch(() => ({}));
      throw new SovereignApiError(resp.status, parseErrorBody(parsed, resp.status));
    }
  }

  async listCompanies(signal?: AbortSignal): Promise<readonly CompanySummary[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: "/api/v1/companies",
      scope: "host",
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map(parseCompanySummary);
  }

  async createCompany(input: {
    readonly slug: string;
    readonly name: string;
    readonly ownerDisplayName: string;
  }): Promise<{
    readonly company: CompanySummary;
    readonly ownerRecoveryPrivateKey: string;
  }> {
    const id = await this.resolveIdentity();
    const stepUp = await this.resolveStepUpEnrollment(id.publicKeyB64u);
    const raw = await this.requestJson({
      method: "POST",
      pathAndQuery: "/api/v1/companies",
      scope: "host",
      body: {
        slug: input.slug,
        name: input.name,
        owner_display_name: input.ownerDisplayName,
        owner_device_name: "Web Browser",
        owner_device_kind: "browser",
        step_up_credential_kind: stepUp.kind,
        ...(stepUp.credentialId !== null ? { step_up_credential_id: stepUp.credentialId } : {}),
        ...(stepUp.publicKeyCoseB64u !== null
          ? { step_up_public_key_cose: stepUp.publicKeyCoseB64u }
          : {}),
      },
    });
    const compObj = isPlainObject(raw.company) ? raw.company : {};
    return {
      company: parseCompanySummary(compObj),
      ownerRecoveryPrivateKey: readString(raw, "owner_recovery_private_key_ed25519"),
    };
  }

  async getBriefing(companyId: string, signal?: AbortSignal): Promise<BriefingResponse> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/briefing`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return parseBriefing(raw);
  }

  async ackBriefing(companyId: string): Promise<string> {
    const raw = await this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/briefing/ack`,
      scope: companyId,
      body: {},
    });
    return readString(raw, "last_visited_at");
  }

  async pauseCompany(companyId: string, reason: string): Promise<CompanySummary> {
    const raw = await this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/pause`,
      scope: companyId,
      body: { reason },
    });
    return parseCompanySummary(raw);
  }

  async resumeCompany(companyId: string, reason: string): Promise<CompanySummary> {
    const raw = await this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/resume`,
      scope: companyId,
      body: { reason },
      allowStepUp: true,
    });
    return parseCompanySummary(raw);
  }

  async listAgents(companyId: string, signal?: AbortSignal): Promise<readonly AgentItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/agents`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((a) => ({
      agent_id: readString(a, "agent_id"),
      slug: readString(a, "slug"),
      name: readString(a, "name"),
      role_summary: readString(a, "role_summary"),
      model_preference: readString(a, "model_preference"),
      sandbox_image: readOptString(a, "sandbox_image"),
      status: readString(a, "status"),
      version: readNumber(a, "version", 1),
      created_at: readString(a, "created_at"),
    }));
  }

  async createAgent(
    companyId: string,
    input: {
      readonly slug: string;
      readonly name: string;
      readonly role_summary: string;
      readonly model_preference: string;
    },
  ): Promise<JsonObject> {
    return this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/agents`,
      scope: companyId,
      body: input,
      headers: { "Idempotency-Key": randomNonceB64u(12) },
      allowStepUp: true,
    });
  }

  async mutateAgentLifecycle(
    companyId: string,
    agentId: string,
    action: "pause" | "resume" | "retire",
  ): Promise<JsonObject> {
    return this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/agents/${agentId}/${action}`,
      scope: companyId,
    });
  }

  async listTasks(companyId: string, signal?: AbortSignal): Promise<readonly TaskItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/tasks`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((t) => ({
      task_id: readString(t, "task_id"),
      parent_task_id: readOptString(t, "parent_task_id"),
      owner_agent_id: readString(t, "owner_agent_id"),
      priority_lane: readNumber(t, "priority_lane", 1),
      title: readString(t, "title"),
      description: readString(t, "description"),
      status: readString(t, "status"),
      git_branch: readString(t, "git_branch"),
      rollback_ref: readOptString(t, "rollback_ref"),
      reverted_at: readOptString(t, "reverted_at"),
      revert_reason: readOptString(t, "revert_reason"),
      human_interventions_count: readNumber(t, "human_interventions_count"),
      version: readNumber(t, "version", 1),
      created_at: readString(t, "created_at"),
      completed_at: readOptString(t, "completed_at"),
    }));
  }

  async createTask(
    companyId: string,
    input: {
      readonly title: string;
      readonly description: string;
      readonly owner_agent_id?: string;
    },
  ): Promise<JsonObject> {
    const body: JsonObject = {
      title: input.title,
      description: input.description,
      ...(input.owner_agent_id ? { owner_agent_id: input.owner_agent_id } : {}),
    };
    return this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/tasks`,
      scope: companyId,
      body,
      headers: { "Idempotency-Key": randomNonceB64u(12) },
    });
  }

  async steerTask(companyId: string, taskId: string, message: string): Promise<JsonObject> {
    return this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/tasks/${taskId}/steer`,
      scope: companyId,
      body: { message },
    });
  }

  async cancelTask(companyId: string, taskId: string): Promise<JsonObject> {
    return this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/tasks/${taskId}/cancel`,
      scope: companyId,
    });
  }

  async undoTask(companyId: string, taskId: string, reason: string | null): Promise<JsonObject> {
    return this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/tasks/${taskId}/undo`,
      scope: companyId,
      body: { reason },
      allowStepUp: true,
    });
  }

  async listSessions(companyId: string, signal?: AbortSignal): Promise<readonly SessionItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/sessions`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((s) => ({
      session_id: readString(s, "session_id"),
      task_id: readString(s, "task_id"),
      agent_id: readString(s, "agent_id"),
      priority_lane: readNumber(s, "priority_lane", 1),
      isolation_scope: readString(s, "isolation_scope", "standard"),
      status: readString(s, "status"),
      turn_count: readNumber(s, "turn_count"),
      cost_micros: readNumber(s, "cost_micros"),
      last_event_seq: readNumber(s, "last_event_seq"),
      created_at: readString(s, "created_at"),
    }));
  }

  async listSessionEvents(
    companyId: string,
    sessionId: string,
    signal?: AbortSignal,
  ): Promise<readonly SessionEventItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/sessions/${sessionId}/events`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((ev) => ({
      session_id: readString(ev, "session_id"),
      event_seq: readNumber(ev, "event_seq"),
      event_type: readString(ev, "event_type"),
      provenance: readString(ev, "provenance"),
      payload: isPlainObject(ev.payload) ? ev.payload : {},
      cost_micros: readNumber(ev, "cost_micros"),
      created_at: readString(ev, "created_at"),
    }));
  }

  async listTriggers(companyId: string, signal?: AbortSignal): Promise<readonly TriggerItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/triggers`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((tr) => ({
      trigger_id: readString(tr, "trigger_id"),
      owner_agent_id: readString(tr, "owner_agent_id"),
      priority_lane: readNumber(tr, "priority_lane", 2),
      kind: readString(tr, "kind"),
      status: readString(tr, "status"),
      paused_reason: readOptString(tr, "paused_reason"),
      fires_today: readNumber(tr, "fires_today"),
      consecutive_failures: readNumber(tr, "consecutive_failures"),
      next_fire_at: readOptString(tr, "next_fire_at"),
      version: readNumber(tr, "version", 1),
    }));
  }

  async triggerAction(
    companyId: string,
    triggerId: string,
    action: "fire" | "pause" | "resume",
  ): Promise<JsonObject> {
    return this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/triggers/${triggerId}/${action}`,
      scope: companyId,
    });
  }

  async listProposalsPage(
    companyId: string,
    options: {
      readonly status?: string;
      readonly cursor?: string | null;
      readonly limit?: number;
      readonly signal?: AbortSignal;
    } = {},
  ): Promise<ProposalPage> {
    const query = buildProposalsQuery(options);
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/proposals${query}`,
      scope: companyId,
      ...(options.signal !== undefined ? { signal: options.signal } : {}),
    });
    return {
      items: readObjectList(raw, "items").map(parseProposalItem),
      next_cursor: readOptString(raw, "next_cursor"),
      has_more: readBool(raw, "has_more", false),
    };
  }

  async listPendingProposals(
    companyId: string,
    signal?: AbortSignal,
  ): Promise<readonly ProposalItem[]> {
    const collected: ProposalItem[] = [];
    const seen = new Set<string>();
    let cursor: string | null = null;
    for (let pageIdx = 0; pageIdx < 25; pageIdx += 1) {
      const page = await this.listProposalsPage(companyId, {
        status: "pending",
        limit: 200,
        ...(cursor !== null ? { cursor } : {}),
        ...(signal !== undefined ? { signal } : {}),
      });
      for (const item of page.items) {
        if (!seen.has(item.proposal_id)) {
          seen.add(item.proposal_id);
          collected.push(item);
        }
      }
      if (!page.has_more || page.next_cursor === null || page.next_cursor === cursor) {
        break;
      }
      cursor = page.next_cursor;
    }
    return collected;
  }

  async listProposals(companyId: string, signal?: AbortSignal): Promise<readonly ProposalItem[]> {
    const page = await this.listProposalsPage(companyId, {
      ...(signal !== undefined ? { signal } : {}),
    });
    return page.items;
  }

  async resolveProposal(
    companyId: string,
    proposalId: string,
    input: {
      readonly decision: "approve" | "steer" | "reject";
      readonly payload_sha256: string;
      readonly resolution_note: string | null;
      readonly cancel_task?: boolean;
    },
  ): Promise<JsonObject> {
    return this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/proposals/${proposalId}/resolve`,
      scope: companyId,
      body: {
        decision: input.decision,
        payload_sha256: input.payload_sha256,
        resolution_note: input.resolution_note,
        cancel_task: input.cancel_task ?? false,
      },
      allowStepUp: true,
    });
  }

  async listExternalActions(
    companyId: string,
    signal?: AbortSignal,
  ): Promise<readonly ExternalActionItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/external-actions`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((ea) => ({
      external_action_id: readString(ea, "external_action_id"),
      session_id: readString(ea, "session_id"),
      connector_id: readOptString(ea, "connector_id"),
      action_risk: readString(ea, "action_risk"),
      window_date: readString(ea, "window_date"),
      amount_micros: readOptNumber(ea, "amount_micros"),
      status: readString(ea, "status"),
      upstream_ref: readOptString(ea, "upstream_ref"),
      created_at: readString(ea, "created_at"),
    }));
  }

  async reconcileExternalAction(
    companyId: string,
    externalActionId: string,
    input: {
      readonly manual_outcome: "confirmed" | "failed";
      readonly upstream_ref: string | null;
      readonly evidence_note: string | null;
    },
  ): Promise<JsonObject> {
    return this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/external-actions/${externalActionId}/reconcile`,
      scope: companyId,
      body: input,
      allowStepUp: true,
    });
  }

  async updateFinding(
    companyId: string,
    findingId: string,
    status: "acknowledged" | "dismissed",
  ): Promise<JsonObject> {
    return this.requestJson({
      method: "PATCH",
      pathAndQuery: `/api/v1/companies/${companyId}/findings/${findingId}`,
      scope: companyId,
      body: { status },
    });
  }

  async promoteFinding(companyId: string, findingId: string): Promise<JsonObject> {
    return this.requestJson({
      method: "POST",
      pathAndQuery: `/api/v1/companies/${companyId}/findings/${findingId}/promote`,
      scope: companyId,
      body: {},
      headers: { "Idempotency-Key": randomNonceB64u(12) },
    });
  }

  async listAudit(companyId: string, signal?: AbortSignal): Promise<readonly AuditItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/audit`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((e) => ({
      audit_id: readString(e, "audit_id"),
      actor_type: readString(e, "actor_type"),
      actor_id: readString(e, "actor_id"),
      event_name: readString(e, "event_name"),
      action_risk: readOptString(e, "action_risk"),
      target_ref: readOptString(e, "target_ref"),
      outcome: readString(e, "outcome"),
      trace_id: readString(e, "trace_id"),
      created_at: readString(e, "created_at"),
    }));
  }

  async getWorkspaceTree(
    companyId: string,
    signal?: AbortSignal,
  ): Promise<{
    readonly headCommitSha: string | null;
    readonly entries: readonly WorkspaceTreeEntry[];
  }> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/workspace/tree`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return {
      headCommitSha: readOptString(raw, "head_commit_sha"),
      entries: readObjectList(raw, "entries").map((e) => ({
        path: readString(e, "path"),
        mode: readNumber(e, "mode"),
        size_bytes: readNumber(e, "size_bytes"),
        blob_sha: readString(e, "blob_sha"),
      })),
    };
  }

  async getWorkspaceFile(
    companyId: string,
    filePath: string,
    signal?: AbortSignal,
  ): Promise<WorkspaceFileData> {
    const q = encodeURIComponent(filePath);
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/workspace/file?path=${q}`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return {
      ref: readString(raw, "ref", "main"),
      path: readString(raw, "path", filePath),
      head_commit_sha: readOptString(raw, "head_commit_sha"),
      content: readString(raw, "content"),
      size_bytes: readNumber(raw, "size_bytes"),
    };
  }

  async putWorkspaceFile(
    companyId: string,
    input: {
      readonly path: string;
      readonly content: string;
      readonly expected_head_sha: string;
      readonly message: string;
    },
  ): Promise<JsonObject> {
    return this.requestJson({
      method: "PUT",
      pathAndQuery: `/api/v1/companies/${companyId}/workspace/file`,
      scope: companyId,
      body: input,
      allowStepUp: true,
    });
  }

  async searchWorkspace(
    companyId: string,
    query: string,
    signal?: AbortSignal,
  ): Promise<readonly WorkspaceSearchHit[]> {
    const q = encodeURIComponent(query);
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/workspace/search?query=${q}`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "results").map((h) => ({
      path: readString(h, "path"),
      line_number: readNumber(h, "line_number"),
      snippet: readString(h, "snippet"),
      score: readNumber(h, "score"),
      expired: readBool(h, "expired"),
    }));
  }

  async getPolicy(companyId: string, signal?: AbortSignal): Promise<PolicyEnvelope> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/policy`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    const pol = isPlainObject(raw.policy) ? raw.policy : {};
    const policy: CompanyPolicyDto = {
      daily_budget_micros: readNumber(pol, "daily_budget_micros", 50_000_000),
      monthly_budget_micros: readOptNumber(pol, "monthly_budget_micros"),
      max_task_cost_micros: readNumber(pol, "max_task_cost_micros", 25_000_000),
      financial_auto_limit_micros: readNumber(pol, "financial_auto_limit_micros", 0),
      daily_financial_limit_micros: readNumber(pol, "daily_financial_limit_micros", 0),
      monthly_financial_limit_micros: readOptNumber(pol, "monthly_financial_limit_micros"),
      max_concurrent_sessions: readNumber(pol, "max_concurrent_sessions", 4),
      default_agent_id: readOptString(pol, "default_agent_id"),
      default_sandbox_image: readString(pol, "default_sandbox_image", "sourdough-sandbox:local"),
      allowed_connectors: [...readStringList(pol, "allowed_connectors")],
      allowed_hosts: [...readStringList(pol, "allowed_hosts")],
    };
    return {
      company_id: readString(raw, "company_id", companyId),
      version: readNumber(raw, "version", 1),
      policy,
    };
  }

  async listConnectors(companyId: string, signal?: AbortSignal): Promise<readonly ConnectorItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/connectors`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((c) => ({
      connector_id: readString(c, "connector_id"),
      slug: readString(c, "slug"),
      kind: readString(c, "kind"),
      status: readString(c, "status"),
      version: readNumber(c, "version", 1),
    }));
  }

  async listMembers(companyId: string, signal?: AbortSignal): Promise<readonly MemberItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/members`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((m) => ({
      member_id: readString(m, "member_id"),
      display_name: readString(m, "display_name"),
      role: readString(m, "role"),
      status: readString(m, "status"),
      last_visited_at: readOptString(m, "last_visited_at"),
    }));
  }

  async listDevices(companyId: string, signal?: AbortSignal): Promise<readonly DeviceItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/devices`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((d) => ({
      device_id: readString(d, "device_id"),
      member_id: readString(d, "member_id"),
      name: readString(d, "name"),
      kind: readString(d, "kind"),
      key_fingerprint_sha256: readString(d, "key_fingerprint_sha256"),
      step_up_capable: readBool(d, "step_up_capable"),
      revoked_at: readOptString(d, "revoked_at"),
    }));
  }

  async listSecrets(companyId: string, signal?: AbortSignal): Promise<readonly SecretItem[]> {
    const raw = await this.requestJson({
      method: "GET",
      pathAndQuery: `/api/v1/companies/${companyId}/secrets`,
      scope: companyId,
      ...(signal !== undefined ? { signal } : {}),
    });
    return readObjectList(raw, "items").map((s) => ({
      secret_id: readString(s, "secret_id"),
      name: readString(s, "name"),
      connector_id: readOptString(s, "connector_id"),
      status: readString(s, "status"),
      version: readNumber(s, "version", 1),
      revoked_at: readOptString(s, "revoked_at"),
    }));
  }

  private async consumeEventStreamBody(
    body: ReadableStream<Uint8Array>,
    onEvent: (eventName: string) => void,
    signal: AbortSignal,
  ): Promise<void> {
    const reader = body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (!signal.aborted) {
      const chunk = await reader.read();
      if (chunk.done) break;
      buf += decoder.decode(chunk.value, { stream: true });
      const frames = buf.split("\n\n");
      buf = frames.pop() ?? "";
      for (const frame of frames) {
        const evLine = frame.split("\n").find((l) => l.startsWith("event:"));
        if (evLine) {
          onEvent(evLine.slice("event:".length).trim());
        }
      }
    }
  }

  async openEventStream(
    companyId: string,
    handlers: {
      readonly onConnected: () => void;
      readonly onEvent: (eventName: string) => void;
      readonly onDisconnect: () => void;
      readonly onAuthError?: () => void;
    },
    signal: AbortSignal,
  ): Promise<void> {
    const pathAndQuery = `/api/v1/companies/${companyId}/events`;
    try {
      const hdrs = await this.signedHeaders({
        scope: companyId,
        method: "GET",
        pathAndQuery,
        bodyText: "",
        extra: { Accept: "text/event-stream" },
      });
      const resp = await fetch(`${this.baseUrl}${pathAndQuery}`, {
        method: "GET",
        headers: hdrs,
        signal,
      });
      if (resp.status === 401 || resp.status === 403) {
        handlers.onAuthError?.();
        handlers.onDisconnect();
        return;
      }
      if (!resp.ok || resp.body === null) {
        handlers.onDisconnect();
        return;
      }
      handlers.onConnected();
      await this.consumeEventStreamBody(resp.body, handlers.onEvent, signal);
      if (!signal.aborted) {
        handlers.onDisconnect();
      }
    } catch {
      if (!signal.aborted) {
        handlers.onDisconnect();
      }
    }
  }
}
