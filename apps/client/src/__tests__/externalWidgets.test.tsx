import { render, screen, fireEvent } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Yogurt } from "@openboa/yogurt/yogurt";
import { ViewBlockRenderer } from "../connectors/ViewBlockRenderer";
import { WidgetGridRenderer } from "../connectors/WidgetGridRenderer";
import { parseCompanyWidgetManifest } from "../connectors/repoWidgets";
import {
  computeEffectiveConnectorAccess,
  resolvePermissionPresetsForConnector,
} from "../connectors/connectorAccess";
import type {
  AgentItem,
  ConnectorItem,
  ConnectorPresetManifest,
  PolicyBindingItem,
  PolicyItem,
} from "../api/types";

describe("REQ-UI-09 & REQ-CONN-06 Declarative Widgets, Multi-Series Charts & Effective Access", () => {
  it("renders metrics, table (with columns[].key labels), single/multi-series charts, markdown, progress, and json layouts", () => {
    const onRefresh = vi.fn();

    const { rerender } = render(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Health Metrics"
          view={{
            connector: "billing",
            view_id: "summary",
            layout: "metrics",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: true,
            error_hint: "Upstream timeout; serving cached snapshot",
            data: { items: [{ label: "Active Invoices", value: 12 }] },
          }}
          onRefresh={onRefresh}
        />
      </Yogurt>,
    );

    expect(screen.getByText("Stale cache")).toBeInTheDocument();
    expect(screen.getByText(/Upstream timeout/)).toBeInTheDocument();
    expect(screen.getByText("Active Invoices")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(onRefresh).toHaveBeenCalledTimes(1);

    // Table with columns[].key + label (ADR-28 canonical shape)
    rerender(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Strategy Leaderboard"
          view={{
            connector: "nautilus_trader",
            view_id: "leaderboard",
            layout: "table",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: {
              columns: [
                { key: "strategy", label: "Strategy" },
                { key: "ret_pct", label: "Cumulative Return (%)", numeric: true },
              ],
              rows: [{ id: "1", strategy: "Momentum-v3", ret_pct: "+4.20%" }],
            },
          }}
          onRefresh={onRefresh}
        />
      </Yogurt>,
    );
    expect(screen.getByText("Cumulative Return (%)")).toBeInTheDocument();
    expect(screen.getByText("Momentum-v3")).toBeInTheDocument();

    // Multi-series union-aligned 0%-based cumulative return comparison chart
    rerender(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Cumulative Return Comparison"
          view={{
            connector: "nautilus_trader",
            view_id: "equity_curve",
            layout: "series",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: {
              unit: "%",
              series: [
                {
                  name: "Momentum-v3",
                  points: [
                    ["09:00", 0],
                    ["10:00", 1.8],
                    ["11:00", 4.2],
                  ],
                },
                {
                  name: "MeanRev-v1",
                  points: [
                    ["09:00", 0],
                    ["11:00", -0.7],
                  ],
                },
              ],
            },
          }}
          onRefresh={onRefresh}
        />
      </Yogurt>,
    );
    expect(screen.getAllByText("Momentum-v3 (%)").length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText("MeanRev-v1 (%)").length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText("No reading")).toBeInTheDocument();
    expect(screen.getAllByText("−0.7").length).toBeGreaterThanOrEqual(1);

    // Markdown & Progress declarative layouts
    rerender(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Quant Research Notes"
          sourceLabel="repo:company/notes/daily.md"
          view={{
            connector: "repo",
            view_id: "notes",
            layout: "markdown",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: { markdown: "## Today\nSharpe improved to **1.84**." },
          }}
          onRefresh={onRefresh}
        />
      </Yogurt>,
    );
    expect(screen.getByText("repo:company/notes/daily.md · layout: markdown")).toBeInTheDocument();
    expect(screen.getByText("1.84")).toBeInTheDocument();

    rerender(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Risk Utilization"
          view={{
            connector: "nautilus_trader",
            view_id: "risk",
            layout: "progress",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: { label: "Drawdown budget used", value: 32, max: 100, value_label: "32%" },
          }}
          onRefresh={onRefresh}
        />
      </Yogurt>,
    );
    expect(screen.getByText("Drawdown budget used")).toBeInTheDocument();

    rerender(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Raw Payload"
          view={{
            connector: "hook",
            view_id: "raw",
            layout: "json",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: { ok: true, mode: "sandbox" },
          }}
          onRefresh={onRefresh}
        />
      </Yogurt>,
    );
    expect(screen.getByText(/"mode": "sandbox"/)).toBeInTheDocument();
  });

  it("parses valid and invalid /repo/company/widgets/*.json manifests safely and renders multi-panel WidgetGridRenderer", () => {
    const valid = parseCompanyWidgetManifest(
      "company/widgets/arena-dashboard.json",
      JSON.stringify({
        title: "Paper Arena Dashboard",
        description: "Multi-strategy return comparison",
        refresh_seconds: 15,
        blocks: [
          {
            id: "kpis",
            title: "Arena KPIs",
            layout: "metrics",
            span: 6,
            source: { kind: "connector_view", connector: "nautilus_trader", view_id: "summary" },
          },
          {
            id: "notes",
            title: "Brief",
            layout: "markdown",
            span: 6,
            source: { kind: "repo_file", path: "company/brief.md", format: "markdown" },
          },
        ],
      }),
    );
    expect(valid.parseError).toBeUndefined();
    expect(valid.manifest?.blocks).toHaveLength(2);

    const invalid = parseCompanyWidgetManifest("company/widgets/broken.json", "{not-json");
    expect(invalid.manifest).toBeNull();
    expect(invalid.parseError).toMatch(/Invalid widget JSON/);

    render(
      <Yogurt appearance="light">
        <WidgetGridRenderer
          items={[
            {
              id: "p1",
              title: "Panel One",
              layout: "metrics",
              span: 6,
              view: {
                connector: "nautilus_trader",
                view_id: "p1",
                layout: "metrics",
                cached_at_ns: 1_700_000_000_000_000_000,
                stale: false,
                data: { items: [{ label: "NAV", value: "$100k" }] },
              },
              onRefresh: vi.fn(),
            },
            {
              id: "p2",
              title: "Panel Two",
              layout: "metrics",
              span: 6,
              view: null,
              error: "Offline",
              onRefresh: vi.fn(),
            },
          ]}
        />
      </Yogurt>,
    );
    expect(screen.getByText("Panel One")).toBeInTheDocument();
    expect(screen.getByText("Panel Two")).toBeInTheDocument();
    expect(screen.getByText("Offline")).toBeInTheDocument();
  });

  it("computes real effective employee access (grant ∩ boundary − deny + live guardrail)", () => {
    const connector: ConnectorItem = {
      connector_id: "c1",
      name: "nautilus_trader",
      adapter_type: "http_webhook",
      environment: "sandbox",
      auth_kind: "bearer",
      inbound_mode: "webhook",
      status: "active",
      actions: ["connector.nautilus_trader.get_portfolio"],
      views: [],
    };
    const agents: AgentItem[] = [
      {
        agent_id: "quant",
        name: "Mina",
        role: "Quant",
        agent_dir: "agents/quant",
        mission: "Research",
        adapter: "acp",
        provider: "codex",
        execution_profile_ref: "default",
        status: "active",
      },
      {
        agent_id: "ceo",
        name: "Kai",
        role: "CEO",
        agent_dir: "agents/ceo",
        mission: "Lead",
        adapter: "acp",
        provider: "codex",
        execution_profile_ref: "default",
        status: "active",
      },
    ];
    const policies: PolicyItem[] = [
      {
        policy_id: "p-bound-restrict",
        name: "ceo-boundary",
        description: "",
        version: 1,
        statements: [
          { statement_id: "s1", effect: "allow", action_pattern: "connector.list", resource_pattern: "*" },
        ],
      },
      {
        policy_id: "p-bound-open",
        name: "spec-boundary",
        description: "",
        version: 1,
        statements: [
          { statement_id: "s2", effect: "allow", action_pattern: "connector.*", resource_pattern: "*" },
        ],
      },
    ];
    const bindings: PolicyBindingItem[] = [
      {
        binding_id: "b1",
        subject_id: "agent:quant",
        policy_id: "p-bound-open",
        policy_name: "spec-boundary",
        binding_kind: "boundary",
        resource_scope: "*",
        granted_by: "board:owner",
        reason: "",
        expires_at_ns: null,
        statements: policies[1].statements!,
      },
      {
        binding_id: "b2",
        subject_id: "agent:quant",
        policy_id: "p-grant",
        policy_name: "connector-access-nautilus_trader-paper",
        binding_kind: "grant",
        resource_scope: "connector:nautilus_trader",
        granted_by: "board:owner",
        reason: "",
        expires_at_ns: null,
        statements: [
          {
            statement_id: "s3",
            effect: "allow",
            action_pattern: "connector.nautilus_trader.*",
            resource_pattern: "connector:nautilus_trader",
          },
        ],
      },
      {
        binding_id: "b3",
        subject_id: "agent:ceo",
        policy_id: "p-bound-restrict",
        policy_name: "ceo-boundary",
        binding_kind: "boundary",
        resource_scope: "*",
        granted_by: "board:owner",
        reason: "",
        expires_at_ns: null,
        statements: policies[0].statements!,
      },
      {
        binding_id: "b4",
        subject_id: "agent:ceo",
        policy_id: "p-grant",
        policy_name: "connector-access-nautilus_trader-paper",
        binding_kind: "grant",
        resource_scope: "connector:nautilus_trader",
        granted_by: "board:owner",
        reason: "",
        expires_at_ns: null,
        statements: [
          {
            statement_id: "s4",
            effect: "allow",
            action_pattern: "connector.nautilus_trader.*",
            resource_pattern: "connector:nautilus_trader",
          },
        ],
      },
    ];

    const res = computeEffectiveConnectorAccess({
      connector,
      agents,
      policies,
      bindings,
      configSnapshot: null,
    });
    expect(res.find((r) => r.agent.agent_id === "quant")?.status).toBe("allowed");
    expect(res.find((r) => r.agent.agent_id === "ceo")?.status).toBe("blocked_boundary");

    const liveRes = computeEffectiveConnectorAccess({
      connector: { ...connector, environment: "live" },
      agents,
      policies,
      bindings,
      configSnapshot: null,
    });
    expect(liveRes.every((r) => r.status === "blocked_live_guardrail")).toBe(true);

    // Backend catalog preset schema parity (preset_id + {name} template expansion)
    const backendPreset: ConnectorPresetManifest = {
      preset_id: "nautilus_trader",
      display_name: "NautilusTrader",
      category: "trading",
      description: "Paper arena boundary",
      adapter_type: "http_webhook",
      default_environment: "sandbox",
      default_auth_kind: "none",
      default_inbound_mode: "webhook",
      default_config: {},
      default_call_policy: { allow_http: true, allow_private_ips: true },
      auth_fields: [
        {
          field_id: "wh",
          label: "Webhook Secret",
          required: false,
          target: "webhook_secret_ref",
          suggested_key: "nautilus_webhook_secret",
        },
      ],
      permission_presets: [
        {
          preset_id: "read_only",
          label: "Read diagnostics only",
          description: "Inspect diagnostics.",
          action_patterns: ["connector.{name}.get_diagnostics"],
        },
        {
          preset_id: "standard",
          label: "Full paper arena",
          description: "Deploy and evaluate paper strategies.",
          action_patterns: ["connector.{name}.*"],
        },
      ],
    };
    const resolved = resolvePermissionPresetsForConnector(connector, [backendPreset]);
    expect(resolved.map((p) => p.preset_id)).toEqual(["read_only", "standard"]);
    expect(resolved[0].action_patterns).toEqual(["connector.nautilus_trader.get_diagnostics"]);
  });
});
