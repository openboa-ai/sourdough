import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeSeededFetch(options?: {
  bootstrapped?: boolean;
  configConflict?: boolean;
}) {
  let bootstrapped = options?.bootstrapped ?? true;
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/healthz")) return jsonResponse({ ok: true, service: "sourdough-server" });
    if (url.endsWith("/v1/admin/status")) {
      return jsonResponse({
        instance_id: "sourdough-main",
        agent_count: bootstrapped ? 2 : 0,
        active_pauses: [],
        repo_backend: "local",
        repo_available: true,
        repo_error: null,
      });
    }
    if (url.endsWith("/v1/admin/bootstrap")) {
      bootstrapped = true;
      return jsonResponse({ agents_created: 2, accounts_created: 7 });
    }
    if (url.endsWith("/v1/admin/events/stream")) {
      const body = new ReadableStream({
        start(c) {
          c.enqueue(new TextEncoder().encode(": heartbeat\n\n"));
        },
      });
      return new Response(body, { status: 200 });
    }
    if (url.endsWith("/v1/admin/config") && init?.method === "PATCH") {
      if (options?.configConflict) {
        return jsonResponse(
          { code: "version_conflict", detail: "Configuration changed concurrently." },
          409,
        );
      }
      return jsonResponse({ ok: true });
    }
    if (url.endsWith("/v1/admin/config")) {
      return jsonResponse({
        config: { company: { name: "sourdough-main", max_parallel_agents: 4 } },
        base_hash: "hash-v1",
        json_schema: {},
        env_overrides: {},
        backend_health: {},
      });
    }
    if (url.includes("/v1/admin/connectors/catalog")) {
      return jsonResponse({ adapters: [] });
    }
    if (url.endsWith("/v1/admin/connectors")) {
      return jsonResponse({
        connectors: [
          {
            connector_id: "conn-1",
            name: "deploy",
            adapter_type: "http_webhook",
            environment: "sandbox",
            auth_kind: "api_key",
            inbound_mode: "webhook",
            status: "active",
            views: [{ view_id: "releases", title: "Releases", layout: "metrics" }],
          },
        ],
      });
    }
    if (url.includes("/v1/connectors/deploy/views/releases")) {
      return jsonResponse({
        connector: "deploy",
        view_id: "releases",
        layout: "metrics",
        cached_at_ns: Date.now() * 1_000_000,
        stale: false,
        data: { items: [{ label: "Active Releases", value: "3" }] },
      });
    }
    if (url.includes("/v1/admin/repos/files")) {
      return jsonResponse({
        files: [
          { path: "CHARTER.md", kind: "file", size_bytes: 83 },
          { path: "agents/ceo/AGENTS.md", kind: "file", size_bytes: 100 },
        ],
      });
    }
    if (url.includes("/v1/admin/repos/log")) {
      return jsonResponse({ commits: [] });
    }
    if (url.includes("/v1/admin/shifts")) {
      return jsonResponse({ shifts: [] });
    }
    if (url.endsWith("/v1/admin/actions/call")) {
      const parsed = JSON.parse(String(init?.body ?? "{}")) as { action: string };
      if (parsed.action === "agent.list") {
        return jsonResponse({
          ok: true,
          action: "agent.list",
          data: {
            agents: [
              {
                agent_id: "ceo",
                display_name: "Executive Lead",
                agent_dir: "agents/ceo",
                mission: "Deliver CHARTER.md objectives",
                adapter: "acp",
                provider: "openai_codex",
                execution_profile_ref: "default",
                status: "active",
              },
              {
                agent_id: "finance",
                display_name: "Finance & Accounting",
                agent_dir: "agents/finance",
                mission: "Maintain balanced general ledger",
                adapter: "acp",
                provider: "openai_codex",
                execution_profile_ref: "default",
                status: "active",
              },
            ],
          },
        });
      }
      if (parsed.action === "collab.list_channels") {
        return jsonResponse({
          ok: true,
          action: "collab.list_channels",
          data: {
            channels: [{ channel_id: "ch-gen", name: "general", kind: "public", topic: "Briefings" }],
          },
        });
      }
      if (parsed.action === "collab.read") {
        return jsonResponse({
          ok: true,
          action: "collab.read",
          data: {
            messages: [
              {
                message_id: 1,
                channel_id: "ch-gen",
                sender_id: "agent:ceo",
                thread_root_id: null,
                body: "Charter reviewed and initial operating plan ready in CHARTER.md.",
                mentions: [],
                links: [],
                created_at_ns: Date.now() * 1_000_000,
              },
            ],
          },
        });
      }
      if (parsed.action === "work.list") {
        return jsonResponse({
          ok: true,
          action: "work.list",
          data: {
            items: [
              {
                work_id: "w-1",
                title: "Publish Q1 operating cadence",
                status: "in_review",
                priority: 1,
                assignee_id: "ceo",
                reviewer_id: "board:owner",
                version: 1,
                description: "Draft weekly executive review rhythm.",
              },
            ],
          },
        });
      }
      return jsonResponse({ ok: true, action: parsed.action, data: {} });
    }
    return jsonResponse({});
  });
}

describe("Sourdough Board Client v2 workflows", () => {
  it("renders Day-0 Founding Wizard when agent_count == 0 and lands on Living Organization", async () => {
    vi.stubGlobal("fetch", makeSeededFetch({ bootstrapped: false }));

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Day-0 Founding Wizard")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Found company" }));

    await waitFor(() => {
      expect(screen.getByText("Living Organization")).toBeInTheDocument();
    });
    expect(screen.queryByText("0ms Pause")).not.toBeInTheDocument();
    expect(screen.queryByText("agent:ceo")).not.toBeInTheDocument();
    vi.unstubAllGlobals();
  });

  it("displays Living Org, inline decision card, first-class external App, and Pause confirmation", async () => {
    vi.stubGlobal("fetch", makeSeededFetch({ bootstrapped: true }));

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Living Organization")).toBeInTheDocument();
    });

    expect(
      screen.getByRole("heading", { name: "Publish Q1 operating cadence" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Needs approval")).toBeInTheDocument();
    expect(screen.getByText(/Charter reviewed and initial operating plan ready/)).toBeInTheDocument();

    // First-class App view appears directly in sidebar navigation
    fireEvent.click(screen.getByRole("button", { name: /deploy/i, hidden: true }));
    await waitFor(() => {
      expect(screen.getByText("Active Releases")).toBeInTheDocument();
    });

    // Pause opens consequence confirmation dialog with What changes / Stays untouched
    fireEvent.click(screen.getByRole("button", { name: "Pause", hidden: true }));
    await waitFor(() => {
      expect(screen.getByText("Pause all autonomous operations?")).toBeInTheDocument();
    });
    expect(screen.getByText("What changes")).toBeInTheDocument();
    expect(screen.getByText("Stays untouched")).toBeInTheDocument();
    vi.unstubAllGlobals();
  });

  it("handles CAS 409 conflict cleanly on System Settings", async () => {
    vi.stubGlobal("fetch", makeSeededFetch({ bootstrapped: true, configConflict: true }));

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Living Organization")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Live", hidden: true }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /System settings/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /System settings/i }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Save settings" })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));

    await waitFor(() => {
      expect(screen.getByText("Settings changed while editing")).toBeInTheDocument();
    });
    vi.unstubAllGlobals();
  });
});
