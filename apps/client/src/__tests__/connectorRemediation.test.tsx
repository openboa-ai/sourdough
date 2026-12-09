import { Yogurt } from "@openboa/yogurt/yogurt";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  AgentItem,
  ConfigSnapshot,
  ConnectorItem,
  ConnectorPresetManifest,
  LoadedRepoWidget,
  PolicyBindingItem,
  PolicyItem,
} from "../api/types";
import { CompanyWidgetView } from "../connectors/CompanyWidgetView";
import { ConnectorAccessPanel } from "../connectors/ConnectorAccessPanel";
import {
  actionMatches,
  computeEffectiveConnectorAccess,
  getExternalEffectPolicy,
  resolvePermissionPresetsForConnector,
} from "../connectors/connectorAccess";
import { ViewBlockRenderer } from "../connectors/ViewBlockRenderer";
import { AppsConnectorsTab } from "../workspaces/apps/AppsConnectorsTab";
import { ExternalAppWorkspace } from "../workspaces/ExternalAppWorkspace";

const mockUseCompany = vi.fn();

vi.mock("../state/companyStore", () => ({
  useCompany: () => mockUseCompany(),
}));

function makeConfigSnapshot(
  effectOverrides: Partial<
    Record<
      "read" | "internal_write" | "external_commit" | "financial_commit",
      "allow" | "require_approval" | "deny"
    >
  > = {},
): ConfigSnapshot {
  return {
    config: {
      company: {
        external_effect_policy: {
          read: "allow",
          internal_write: "allow",
          external_commit: "require_approval",
          financial_commit: "deny",
          ...effectOverrides,
        },
      },
    },
    base_hash: "h1",
    json_schema: {},
    env_overrides: {},
    backend_health: {},
  };
}

function makeBaseConnector(overrides: Partial<ConnectorItem> = {}): ConnectorItem {
  return {
    connector_id: "conn-1",
    name: "nt_paper",
    adapter_type: "http_webhook",
    preset_id: "demo_service",
    ledger_authority: "none",
    target_binding: {
      account_label: "demo-workspace",
      resource_scopes: [],
      allowed_auth_hosts: [],
    },
    auth_kind: "bearer",
    secret_ref: "file:nt_token",
    secret_present: true,
    inbound_mode: "webhook",
    webhook_secret_ref: null,
    webhook_secret_present: false,
    status: "active",
    stream_status: null,
    config: {},
    call_policy: {
      action_policies: {
        get_diagnostics: { effect_class: "read" },
        deploy_paper: { effect_class: "internal_write" },
      },
    },
    actions: ["connector.nt_paper.get_diagnostics", "connector.nt_paper.deploy_paper"],
    views: [],
    ...overrides,
  };
}

function makeAgent(id: string, name: string): AgentItem {
  return {
    agent_id: id,
    name,
    agent_dir: `agents/${id}`,
    mission: "Deliver outcomes",
    adapter: "codex",
    provider: "openai",
    execution_profile_ref: "default",
    status: "active",
  };
}

function makeCompanyCtx(overrides: Record<string, unknown> = {}) {
  return {
    connected: true,
    baseUrl: "http://127.0.0.1:8080",
    client: {
      callAction: vi.fn(async () => ({ policy_id: "pol-new" })),
      fetchConnectorView: vi.fn(async () => ({
        connector: "nt_paper",
        view_id: "summary",
        layout: "metrics",
        cached_at_ns: 1_700_000_000_000_000_000,
        stale: false,
        data: { items: [{ label: "NAV", value: "$10,000" }] },
      })),
      readRepoFile: vi.fn(async () => ({ path: "a.md", ref: "main", content: "# ok" })),
      reconcileConnector: vi.fn(async () => ({ outcome: "still_pending" })),
      resolveOutbox: vi.fn(async () => ({})),
      syncConnector: vi.fn(async () => ({ actions: [] })),
      testConnector: vi.fn(async () => ({ ok: true, detail: "ok" })),
      deleteConnector: vi.fn(async () => ({})),
      startConnectorOauth: vi.fn(async () => ({
        authorize_url: "https://github.com/login/oauth/authorize",
      })),
      engagePause: vi.fn(async () => ({})),
      resumePause: vi.fn(async () => ({})),
    },
    data: {
      status: {
        instance_id: "inst-1",
        agent_count: 1,
        active_pauses: [],
        repo_backend: "local",
        repo_available: true,
        repo_error: null,
      },
      configSnapshot: makeConfigSnapshot(),
      agents: [],
      policies: [],
      policyBindings: [],
      connectors: [],
      catalog: [],
      catalogPresets: [],
      outbox: [],
      repoWidgets: [],
    },
    activeRoute: { kind: "app_view", connectorName: "nt_paper" },
    activeAppView: { connectorName: "nt_paper" },
    openConnectApp: vi.fn(),
    openAppSettings: vi.fn(),
    openAppView: vi.fn(),
    openRepoFile: vi.fn(),
    refreshAll: vi.fn(async () => undefined),
    pushToast: vi.fn(),
    ...overrides,
  };
}

describe("P0-3: ConnectorAccess logic & zero shared-boundary mutation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("reads company.external_effect_policy, honors require_approval statements, and resolves preset_id", () => {
    expect(getExternalEffectPolicy(null).external_commit).toBe("require_approval");
    expect(getExternalEffectPolicy(makeConfigSnapshot()).financial_commit).toBe("deny");
    expect(
      getExternalEffectPolicy(makeConfigSnapshot({ financial_commit: "allow" })).financial_commit,
    ).toBe("allow");

    expect(actionMatches("connector.nt.*", "connector.nt.sub.action")).toBe(true);
    expect(actionMatches("connector.*", "connector.nt.get")).toBe(true);
    expect(actionMatches("connector.gh.*", "connector.nt.get")).toBe(false);

    const presets: ConnectorPresetManifest[] = [
      {
        preset_id: "github",
        display_name: "GitHub",
        category: "Engineering",
        description: "GitHub MCP",
        adapter_type: "mcp",
        default_ledger_authority: "none",
        default_target_binding: { account_label: "github-org" },
        default_auth_kind: "oauth2",
        default_inbound_mode: "webhook",
        default_config: {},
        default_call_policy: {},
        auth_fields: [],
        permission_presets: [
          {
            preset_id: "gh_ro",
            label: "GitHub Read Only",
            description: "Read",
            action_patterns: ["connector.{name}.list_issues"],
          },
        ],
      },
    ];
    const customNameGh = makeBaseConnector({
      name: "my_custom_code_conn",
      adapter_type: "mcp",
      preset_id: "github",
    });
    const resolved = resolvePermissionPresetsForConnector(customNameGh, presets);
    expect(resolved[0]?.preset_id).toBe("gh_ro");
    expect(resolved[0]?.action_patterns).toEqual(["connector.my_custom_code_conn.list_issues"]);

    // Financial commit connector: employee with 0 grants MUST be "none", NOT "blocked_effect_policy".
    const payConn = makeBaseConnector({
      name: "billing_auth",
      ledger_authority: "authoritative",
      actions: ["connector.billing_auth.transfer_funds"],
      call_policy: { action_policies: { transfer_funds: { effect_class: "financial_commit" } } },
    });
    const alice = makeAgent("alice", "Alice");
    const bob = makeAgent("bob", "Bob");
    const carol = makeAgent("carol", "Carol");
    const grantStmts = [
      {
        statement_id: "st-1",
        effect: "allow" as const,
        action_pattern: "connector.billing_auth.*",
        resource_pattern: "connector:billing_auth",
        condition: {},
      },
    ];
    const reqApprovalStmts = [
      {
        statement_id: "st-2",
        effect: "require_approval" as const,
        action_pattern: "connector.billing_auth.*",
        resource_pattern: "connector:billing_auth",
        condition: {},
      },
    ];
    const grantPol: PolicyItem = {
      policy_id: "p-grant",
      name: "conn-grant-billing_auth-bob",
      description: "",
      version: 1,
      statements: grantStmts,
    };
    const reqPol: PolicyItem = {
      policy_id: "p-req",
      name: "conn-grant-billing_auth-carol",
      description: "",
      version: 1,
      statements: reqApprovalStmts,
    };
    const bindings: PolicyBindingItem[] = [
      {
        binding_id: "b-bob",
        subject_id: "agent:bob",
        policy_id: "p-grant",
        policy_name: "conn-grant-billing_auth-bob",
        binding_kind: "grant",
        resource_scope: "connector:billing_auth",
        granted_by: "board:owner",
        reason: "grant",
        expires_at_ns: null,
        statements: grantStmts,
      },
      {
        binding_id: "b-carol",
        subject_id: "agent:carol",
        policy_id: "p-req",
        policy_name: "conn-grant-billing_auth-carol",
        binding_kind: "grant",
        resource_scope: "connector:billing_auth",
        granted_by: "board:owner",
        reason: "approval-gated grant",
        expires_at_ns: null,
        statements: reqApprovalStmts,
      },
    ];
    const blockedRows = computeEffectiveConnectorAccess({
      connector: payConn,
      agents: [alice, bob, carol],
      policies: [grantPol, reqPol],
      bindings,
      configSnapshot: makeConfigSnapshot({ financial_commit: "deny" }),
    });
    expect(blockedRows.find((r) => r.agent.agent_id === "alice")?.status).toBe("none");
    expect(blockedRows.find((r) => r.agent.agent_id === "bob")?.status).toBe(
      "blocked_effect_policy",
    );
    expect(blockedRows.find((r) => r.agent.agent_id === "carol")?.status).toBe(
      "blocked_effect_policy",
    );

    const allowedRows = computeEffectiveConnectorAccess({
      connector: payConn,
      agents: [alice, bob, carol],
      policies: [grantPol, reqPol],
      bindings,
      configSnapshot: makeConfigSnapshot({ financial_commit: "allow" }),
    });
    expect(allowedRows.find((r) => r.agent.agent_id === "bob")?.status).toBe("allowed");
    expect(allowedRows.find((r) => r.agent.agent_id === "carol")?.status).toBe("requires_approval");

    // Server-resolved action_effect_classes classifies HTTP GET read actions as "read"
    // without requiring an explicit call_policy.action_policies override.
    const httpReadConn = makeBaseConnector({
      name: "http_reader",
      actions: ["connector.http_reader.get_status"],
      action_effect_classes: { "connector.http_reader.get_status": "read" },
      call_policy: { allowed_hosts: ["api.example.com"] },
    });
    const readerGrant = [
      {
        statement_id: "st-read",
        effect: "allow" as const,
        action_pattern: "connector.http_reader.get_status",
        resource_pattern: "connector:http_reader",
        condition: {},
      },
    ];
    const readRows = computeEffectiveConnectorAccess({
      connector: httpReadConn,
      agents: [bob],
      policies: [
        {
          policy_id: "p-read",
          name: "conn-grant-http_reader-bob",
          description: "",
          version: 1,
          statements: readerGrant,
        },
      ],
      bindings: [
        {
          binding_id: "b-read",
          subject_id: "agent:bob",
          policy_id: "p-read",
          policy_name: "conn-grant-http_reader-bob",
          binding_kind: "grant",
          resource_scope: "connector:http_reader",
          granted_by: "board:owner",
          reason: "read grant",
          expires_at_ns: null,
          statements: readerGrant,
        },
      ],
      configSnapshot: makeConfigSnapshot({ external_commit: "deny" }),
    });
    expect(readRows[0]?.status).toBe("allowed");
  });

  it("ConnectorAccessPanel upserts dedicated conn-grant, revokes stale grant, and NEVER mutates shared boundary", async () => {
    const conn = makeBaseConnector({ name: "nt_paper", preset_id: "demo_service" });
    const analyst = makeAgent("analyst", "Operations Analyst");
    const sharedStmts = [
      {
        statement_id: "st-shared",
        effect: "allow" as const,
        action_pattern: "work.*",
        resource_pattern: "*",
        condition: {},
      },
    ];
    const sharedBoundary: PolicyItem = {
      policy_id: "pol-shared-boundary",
      name: "specialist-contributor-boundary",
      description: "Shared boundary",
      version: 2,
      statements: sharedStmts,
    };
    const staleStmts = [
      {
        statement_id: "st-stale",
        effect: "allow" as const,
        action_pattern: "connector.nt_paper.get_diagnostics",
        resource_pattern: "connector:nt_paper",
        condition: {},
      },
    ];
    const staleGrant: PolicyItem = {
      policy_id: "pol-stale",
      name: "connector-access-nt_paper-old",
      description: "Old grant",
      version: 1,
      statements: staleStmts,
    };
    const bindings: PolicyBindingItem[] = [
      {
        binding_id: "bind-stale",
        subject_id: "agent:analyst",
        policy_id: "pol-stale",
        policy_name: "connector-access-nt_paper-old",
        binding_kind: "grant",
        resource_scope: "connector:nt_paper",
        granted_by: "board:owner",
        reason: "old",
        expires_at_ns: null,
        statements: staleStmts,
      },
      {
        binding_id: "bind-shared-boundary",
        subject_id: "agent:analyst",
        policy_id: "pol-shared-boundary",
        policy_name: "specialist-contributor-boundary",
        binding_kind: "boundary",
        resource_scope: "*",
        granted_by: "board:owner",
        reason: "hire",
        expires_at_ns: null,
        statements: sharedStmts,
      },
    ];

    const callAction = vi.fn(async (action: string, args: Record<string, unknown>) => {
      if (action === "policy.upsert" && args.name === "conn-grant-nt_paper-analyst") {
        return { policy_id: "pol-conn-grant" };
      }
      if (action === "policy.upsert" && args.name === "agent-boundary-analyst") {
        return { policy_id: "pol-dedicated-boundary" };
      }
      return {};
    });
    const ctx = makeCompanyCtx({
      client: { ...makeCompanyCtx().client, callAction },
      data: {
        ...makeCompanyCtx().data,
        agents: [analyst],
        policies: [sharedBoundary, staleGrant],
        policyBindings: bindings,
      },
    });
    mockUseCompany.mockReturnValue(ctx);

    render(
      <Yogurt appearance="light">
        <ConnectorAccessPanel connector={conn} />
      </Yogurt>,
    );

    expect(screen.getByText("Blocked (boundary)")).toBeInTheDocument();

    // 1. Update grant: creates conn-grant-nt_paper-analyst, binds it, revokes stale binding, NEVER touches shared boundary!
    fireEvent.click(screen.getByRole("button", { name: "Update grant" }));
    await waitFor(() => {
      expect(callAction).toHaveBeenCalledWith(
        "policy.upsert",
        expect.objectContaining({ name: "conn-grant-nt_paper-analyst" }),
      );
      expect(callAction).toHaveBeenCalledWith(
        "policy.binding",
        expect.objectContaining({
          mode: "bind",
          policy_id: "pol-conn-grant",
          binding_kind: "grant",
          resource_scope: "connector:nt_paper",
        }),
      );
      expect(callAction).toHaveBeenCalledWith("policy.binding", {
        mode: "revoke",
        binding_id: "bind-stale",
      });
    });
    expect(
      callAction.mock.calls.some(
        ([action, args]) =>
          action === "policy.upsert" && args.name === "specialist-contributor-boundary",
      ),
    ).toBe(false);

    // 2. Adjust boundary: opens ConsequenceConfirmDialog (requireHold) & never mutates shared boundary.
    callAction.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Adjust boundary…" }));
    expect(
      screen.getByText(/Shared company boundary policies and all other employees/i),
    ).toBeInTheDocument();
    expect(callAction).not.toHaveBeenCalled();

    // HoldButton completes after its hold duration; advance fake timers while holding.
    vi.useFakeTimers();
    try {
      const holdBtn = screen.getByRole("button", { name: /Assign dedicated boundary/i });
      fireEvent.pointerDown(holdBtn);
      await act(async () => {
        vi.advanceTimersByTime(1500);
      });
      fireEvent.pointerUp(holdBtn);
    } finally {
      vi.useRealTimers();
    }

    await waitFor(() => {
      expect(callAction).toHaveBeenCalledWith(
        "policy.upsert",
        expect.objectContaining({ name: "agent-boundary-analyst" }),
      );
    });
    const order = callAction.mock.calls.map(
      ([a, args]) => `${a}:${String(args.mode ?? args.name)}`,
    );
    const bindIdx = order.indexOf("policy.binding:bind");
    const revokeIdx = order.indexOf("policy.binding:revoke");
    expect(bindIdx).toBeGreaterThan(-1);
    expect(revokeIdx).toBeGreaterThan(bindIdx);
    expect(
      callAction.mock.calls.some(
        ([action, args]) =>
          action === "policy.upsert" && args.name === "specialist-contributor-boundary",
      ),
    ).toBe(false);
  });
});

describe("P1-6 & P2: Widget refresh clamp/TTL, instance cache reset, 2-step sync, badges & metrics delta", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders CompanyWidgetView via Plane 1 renderAppView and polls clamped refresh_seconds with refresh=false", async () => {
    const widget: LoadedRepoWidget = {
      id: "ops",
      path: "company/widgets/ops.widget.json",
      title: "Ops",
      manifest: {
        id: "ops",
        title: "Ops",
        refresh_seconds: 1,
        blocks: [
          {
            id: "b1",
            title: "Summary",
            layout: "metrics",
            source: { kind: "connector_view", connector: "nt", view_id: "summary" },
          },
        ],
      },
    };

    vi.useFakeTimers();
    const renderAppView = vi.fn(async () => ({
      id: "ops",
      path: "company/widgets/ops.widget.json",
      title: "Ops",
      refresh_seconds: 5,
      rendered_at_ns: 1_700_000_000_000_000_000,
      blocks: [
        {
          id: "b1",
          title: "Summary",
          layout: "metrics" as const,
          source_kind: "connector_view" as const,
          source_label: "connector:nt/summary",
          connector: "nt",
          view_id: "summary",
          cached_at_ns: 1_700_000_000_000_000_000,
          stale: false,
          data: { items: [{ label: "NAV", value: "100" }] },
        },
      ],
    }));
    mockUseCompany.mockReturnValue(
      makeCompanyCtx({
        client: { ...makeCompanyCtx().client, renderAppView },
        data: { ...makeCompanyCtx().data, repoWidgets: [widget] },
      }),
    );

    render(
      <Yogurt appearance="light">
        <CompanyWidgetView widgetPath="company/widgets/ops.widget.json" />
      </Yogurt>,
    );

    await act(async () => {
      await Promise.resolve();
    });
    expect(renderAppView).toHaveBeenCalledWith("ops", false);

    // Advance 5 seconds -> periodic poll MUST call Plane 1 renderAppView with refresh=false.
    await act(async () => {
      vi.advanceTimersByTime(5000);
      await Promise.resolve();
    });
    expect(renderAppView).toHaveBeenCalledTimes(2);
    expect(renderAppView).toHaveBeenNthCalledWith(2, "ops", false);

    fireEvent.click(screen.getByRole("button", { name: "Refresh all" }));
    await act(async () => {
      await Promise.resolve();
    });
    expect(renderAppView).toHaveBeenNthCalledWith(3, "ops", true);
  });

  it("CompanyWidgetView keeps rendered blocks stable across repoWidgets reference updates and shows refresh error notices", async () => {
    let callCount = 0;
    const renderAppView = vi.fn(async () => {
      callCount += 1;
      if (callCount === 2) {
        throw new Error("Control Plane unreachable");
      }
      return {
        id: "ops",
        path: "company/widgets/ops.widget.json",
        title: "Ops",
        rendered_at_ns: 1_700_000_000_000_000_000,
        blocks: [
          {
            id: "b1",
            title: "Summary",
            layout: "metrics" as const,
            source_kind: "core_metric" as const,
            source_label: "core:work_summary",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: { items: [{ label: "Total Work", value: 4 }] },
          },
        ],
      };
    });
    const makeWidget = (): LoadedRepoWidget => ({
      id: "ops",
      path: "company/widgets/ops.widget.json",
      title: "Ops",
      manifest: { id: "ops", title: "Ops", blocks: [] },
    });
    const baseClient = { ...makeCompanyCtx().client, renderAppView };
    mockUseCompany.mockReturnValue(
      makeCompanyCtx({
        client: baseClient,
        data: { ...makeCompanyCtx().data, repoWidgets: [makeWidget()] },
      }),
    );

    const { rerender } = render(
      <Yogurt appearance="light">
        <CompanyWidgetView widgetPath="company/widgets/ops.widget.json" />
      </Yogurt>,
    );
    await act(async () => {
      await Promise.resolve();
    });
    expect(renderAppView).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Total Work")).toBeTruthy();

    // Background snapshot update replaces widget object reference -> MUST NOT re-fetch or wipe!
    mockUseCompany.mockReturnValue(
      makeCompanyCtx({
        client: baseClient,
        data: { ...makeCompanyCtx().data, repoWidgets: [makeWidget()] },
      }),
    );
    rerender(
      <Yogurt appearance="light">
        <CompanyWidgetView widgetPath="company/widgets/ops.widget.json" />
      </Yogurt>,
    );
    await act(async () => {
      await Promise.resolve();
    });
    expect(renderAppView).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Total Work")).toBeTruthy();

    // Manual refresh failure shows danger Notice even while prior blocks remain rendered.
    fireEvent.click(screen.getByRole("button", { name: "Refresh all" }));
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByText("Control Plane unreachable")).toBeTruthy();
    expect(screen.getByText("Total Work")).toBeTruthy();
  });

  it("ExternalAppWorkspace resets cache on instance_id change, caps header badges <= 2, and gates manual outbox resolution", async () => {
    let fetchCount = 0;
    const fetchConnectorView = vi.fn(async () => {
      fetchCount += 1;
      return {
        connector: "nt_paper",
        view_id: "summary",
        layout: "metrics" as const,
        cached_at_ns: 1_700_000_000_000_000_000,
        stale: false,
        data: { items: [{ label: "Instance Fetch", value: `run-${fetchCount}` }] },
      };
    });
    const resolveOutbox = vi.fn(async () => ({}));
    const conn = makeBaseConnector({
      name: "nt_paper",
      ledger_authority: "none",
      auth_kind: "bearer",
      secret_present: false,
      inbound_mode: "stream",
      stream_status: "connected",
      views: [{ view_id: "summary", title: "Summary", layout: "metrics", ttl_seconds: 30 }],
    });
    const baseData = makeCompanyCtx().data;
    const ctx1 = makeCompanyCtx({
      client: { ...makeCompanyCtx().client, fetchConnectorView, resolveOutbox },
      data: {
        ...baseData,
        status: {
          ...baseData.status,
          instance_id: "inst-A",
          active_pauses: ["connector:nt_paper"],
        },
        connectors: [conn],
        outbox: [
          {
            outbox_id: "ob-1",
            idempotency_key: "ik-1",
            connector_id: conn.connector_id,
            action_name: "deploy_paper",
            actor_id: "agent:ceo",
            state: "outcome_unknown",
            external_ref_id: null,
          },
        ],
      },
    });
    mockUseCompany.mockReturnValue(ctx1);

    const { container, rerender } = render(
      <Yogurt appearance="light">
        <ExternalAppWorkspace />
      </Yogurt>,
    );

    await waitFor(() => {
      expect(screen.getByText("run-1")).toBeInTheDocument();
    });

    // Header badge density <= 2 even when paused + secret missing + stream connected!
    const headerRow = container.querySelector(".sd-stage-inner > div > div");
    const headerBadges = headerRow ? headerRow.querySelectorAll(".yg-badge") : [];
    expect(headerBadges.length).toBeLessThanOrEqual(2);
    expect(screen.getByText("Paused")).toBeInTheDocument();

    // Clicking Mark failed opens ConsequenceConfirmDialog and does NOT call resolveOutbox directly.
    fireEvent.click(screen.getByRole("button", { name: "Mark failed" }));
    expect(screen.getByText(/Manually mark "deploy_paper" as failed/i)).toBeInTheDocument();
    expect(resolveOutbox).not.toHaveBeenCalled();

    // Switching instance_id resets cached view payload and fetches fresh data.
    const ctx2 = {
      ...ctx1,
      data: {
        ...ctx1.data,
        status: { ...ctx1.data.status, instance_id: "inst-B" },
      },
    };
    mockUseCompany.mockReturnValue(ctx2);
    rerender(
      <Yogurt appearance="light">
        <ExternalAppWorkspace />
      </Yogurt>,
    );
    await waitFor(() => {
      expect(screen.getByText("run-2")).toBeInTheDocument();
    });
  });

  it("AppsConnectorsTab runs 2-step pin preview -> approve with expected_pins for pinnable adapters", async () => {
    const syncConnector = vi.fn(async (_name: string, opts?: Record<string, unknown>) => {
      if (opts?.preview) {
        return {
          actions: [],
          pending_pins: [{ name: "list_issues", summary: "List issues", sha256: "abc123def456" }],
        };
      }
      return { actions: ["connector.gh.list_issues"], approved: true };
    });
    const ghConn = makeBaseConnector({
      connector_id: "c-gh",
      name: "gh",
      adapter_type: "mcp",
      preset_id: "github",
    });
    mockUseCompany.mockReturnValue(
      makeCompanyCtx({
        client: { ...makeCompanyCtx().client, syncConnector },
        data: {
          ...makeCompanyCtx().data,
          connectors: [ghConn],
          catalog: [
            {
              adapter_type: "mcp",
              config_schema: {},
              oauth_config: null,
              views: [],
              capabilities: {
                supports_outbound: true,
                supports_webhook_inbound: false,
                supports_stream_inbound: true,
                supports_idempotency_key: true,
                supports_reconcile: true,
                supports_views: false,
                supports_pinning: true,
                requires_explicit_read_only_policy: true,
                supports_oauth_discovery: true,
              },
            },
          ],
        },
      }),
    );

    render(
      <Yogurt appearance="light">
        <AppsConnectorsTab />
      </Yogurt>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Sync" }));
    await waitFor(() => {
      expect(syncConnector).toHaveBeenCalledWith("gh", { preview: true });
      expect(screen.getByText(/Approve tool schema pins for "gh"/i)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /Approve & Pin/i }));
    await waitFor(() => {
      expect(syncConnector).toHaveBeenCalledWith("gh", {
        approve: true,
        expected_pins: { list_issues: "abc123def456" },
      });
    });
  });

  it("ViewBlockRenderer renders metrics delta and U+2212 minus in metrics and numeric table cells", () => {
    const onRefresh = vi.fn();
    const { container, rerender } = render(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Service KPIs"
          onRefresh={onRefresh}
          view={{
            connector: "demo",
            view_id: "kpis",
            layout: "metrics",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: {
              items: [
                { label: "Error Rate", value: "-3.4%", delta: "-0.8%" },
                { label: "Throughput Score", value: "1.92", delta: "+0.14" },
              ],
            },
          }}
        />
      </Yogurt>,
    );

    expect(screen.getByText("−3.4%")).toBeInTheDocument();
    expect(screen.getByText("−0.8%")).toBeInTheDocument();
    expect(screen.getByText("+0.14")).toBeInTheDocument();
    const deltas = container.querySelectorAll(".sd-metric-delta");
    expect(deltas.length).toBe(2);
    expect(deltas[0]?.getAttribute("data-direction")).toBe("down");
    expect(deltas[1]?.getAttribute("data-direction")).toBe("up");

    rerender(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Positions"
          onRefresh={onRefresh}
          view={{
            connector: "nt",
            view_id: "positions",
            layout: "table",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: {
              columns: [
                { key: "symbol", label: "Symbol" },
                { key: "pnl", label: "PnL", numeric: true },
              ],
              rows: [{ id: "1", symbol: "BTC-USD", pnl: "-125.50" }],
            },
          }}
        />
      </Yogurt>,
    );
    expect(screen.getByText("BTC-USD")).toBeInTheDocument();
    expect(screen.getByText("−125.50")).toBeInTheDocument();
  });

  it("ViewBlockRenderer normalizes external connector non-numeric-flagged tables and keeps metadata deltas flat", () => {
    const onRefresh = vi.fn();
    const { container, rerender } = render(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Arena KPIs"
          onRefresh={onRefresh}
          view={{
            connector: "nt",
            view_id: "arena_kpis",
            layout: "metrics",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: {
              items: [
                { label: "Trials", value: 42, delta: "Best DSR 0.950" },
                { label: "Verdict", value: "INCONCLUSIVE", delta: "Live window 12.5h" },
              ],
            },
          }}
        />
      </Yogurt>,
    );
    const deltas = container.querySelectorAll(".sd-metric-delta");
    expect(deltas.length).toBe(2);
    expect(deltas[0]?.getAttribute("data-direction")).toBe("flat");
    expect(deltas[1]?.getAttribute("data-direction")).toBe("flat");

    rerender(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Strategy Leaderboard"
          onRefresh={onRefresh}
          view={{
            connector: "nt",
            view_id: "strategy_leaderboard",
            layout: "table",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: {
              columns: [
                { key: "name", label: "Strategy" },
                { key: "net_return_pct", label: "Net Return" },
                { key: "funding_usdt", label: "Funding / Fee" },
                { key: "timestamp", label: "Time (UTC)" },
              ],
              rows: [
                {
                  id: "1",
                  name: "ema-cross-v1",
                  net_return_pct: "-3.45%",
                  funding_usdt: "-0.0050 fee",
                  timestamp: "2026-12-08T01:00:00Z",
                },
              ],
            },
          }}
        />
      </Yogurt>,
    );
    expect(screen.getByText("ema-cross-v1")).toBeInTheDocument();
    expect(screen.getByText("−3.45%")).toBeInTheDocument();
    expect(screen.getByText("−0.0050 fee")).toBeInTheDocument();
    expect(screen.getByText("2026-12-08T01:00:00Z")).toBeInTheDocument();
  });

  it("ConnectorAccessPanel clones multiple restricting boundaries independently without union widening", async () => {
    const calls: Array<{ action: string; args: Record<string, unknown> }> = [];
    let nextId = 1;
    const callAction = vi.fn(async (action: string, args: Record<string, unknown>) => {
      calls.push({ action, args });
      if (action === "policy.upsert") {
        return { policy_id: `pol-ded-${nextId++}` };
      }
      return {};
    });

    const conn = makeBaseConnector({ name: "gh", preset_id: "github" });
    const agent = makeAgent("analyst", "Analyst");
    const b1Stmts = [
      {
        statement_id: "s-b1",
        effect: "allow" as const,
        action_pattern: "work.*",
        resource_pattern: "*",
      },
    ];
    const b2Stmts = [
      {
        statement_id: "s-b2",
        effect: "allow" as const,
        action_pattern: "ledger.report",
        resource_pattern: "*",
      },
    ];
    const b1: PolicyItem = {
      policy_id: "pol-b1",
      name: "shared-work-boundary",
      description: "Work boundary",
      version: 1,
      statements: b1Stmts,
    };
    const b2: PolicyItem = {
      policy_id: "pol-b2",
      name: "shared-ledger-boundary",
      description: "Ledger boundary",
      version: 1,
      statements: b2Stmts,
    };
    const unboundStale: PolicyItem = {
      policy_id: "pol-stale",
      name: "agent-boundary-analyst",
      description: "Stale unbound policy",
      version: 1,
      statements: [
        { statement_id: "s-stale", effect: "allow", action_pattern: "*", resource_pattern: "*" },
      ],
    };
    const grant: PolicyBindingItem = {
      binding_id: "bnd-g",
      subject_id: "agent:analyst",
      policy_id: "pol-g",
      policy_name: "conn-grant-gh-analyst",
      binding_kind: "grant",
      resource_scope: "connector:gh",
      granted_by: "board:owner",
      reason: "",
      expires_at_ns: null,
      statements: [
        {
          statement_id: "s-g",
          effect: "allow",
          action_pattern: "connector.gh.get_*",
          resource_pattern: "connector:gh",
        },
      ],
    };
    const b1Bind: PolicyBindingItem = {
      binding_id: "bnd-b1",
      subject_id: "agent:analyst",
      policy_id: "pol-b1",
      policy_name: "shared-work-boundary",
      binding_kind: "boundary",
      resource_scope: "*",
      granted_by: "board:owner",
      reason: "",
      expires_at_ns: null,
      statements: b1Stmts,
    };
    const b2Bind: PolicyBindingItem = {
      binding_id: "bnd-b2",
      subject_id: "agent:analyst",
      policy_id: "pol-b2",
      policy_name: "shared-ledger-boundary",
      binding_kind: "boundary",
      resource_scope: "*",
      granted_by: "board:owner",
      reason: "",
      expires_at_ns: null,
      statements: b2Stmts,
    };

    mockUseCompany.mockReturnValue(
      makeCompanyCtx({
        client: { ...makeCompanyCtx().client, callAction },
        data: {
          ...makeCompanyCtx().data,
          agents: [agent],
          policies: [b1, b2, unboundStale],
          policyBindings: [grant, b1Bind, b2Bind],
          connectors: [conn],
        },
      }),
    );

    render(
      <Yogurt appearance="light">
        <ConnectorAccessPanel connector={conn} />
      </Yogurt>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Adjust boundary…" }));
    vi.useFakeTimers();
    try {
      const holdBtn = screen.getByRole("button", { name: /Assign dedicated boundary/i });
      fireEvent.pointerDown(holdBtn);
      await act(async () => {
        vi.advanceTimersByTime(1500);
      });
      fireEvent.pointerUp(holdBtn);
    } finally {
      vi.useRealTimers();
    }

    await waitFor(() => {
      const upserts = calls.filter((c) => c.action === "policy.upsert");
      expect(upserts.length).toBe(2);
      // Neither shared boundary mutated, nor unioned together, nor hijacked by unbound wildcard!
      for (const up of upserts) {
        expect(up.args.name).not.toBe("shared-work-boundary");
        expect(up.args.name).not.toBe("shared-ledger-boundary");
        const stmts = up.args.statements as Array<{ action_pattern: string }>;
        const pats = stmts.map((s) => s.action_pattern);
        expect(pats).not.toContain("*");
        expect(pats.includes("work.*") && pats.includes("ledger.report")).toBe(false);
        expect(pats).toContain("connector.gh.get_*");
      }
      const revokes = calls.filter(
        (c) => c.action === "policy.binding" && c.args.mode === "revoke",
      );
      expect(revokes.map((r) => r.args.binding_id).sort()).toEqual(["bnd-b1", "bnd-b2"]);
    });
  });
});
