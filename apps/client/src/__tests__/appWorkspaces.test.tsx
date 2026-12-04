import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Sourdough Board Client workflows (Founding Wizard, 6 workspaces & CAS 409)", () => {
  it("renders Day-0 Founding Wizard when agent_count == 0 and completes bootstrap", async () => {
    let bootstrapped = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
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
                  mission: "Deliver CHARTER.md",
                  adapter: "acp",
                  provider: "openai_codex",
                  execution_profile_ref: "default",
                  status: "active",
                },
              ],
            },
          });
        }
        return jsonResponse({ ok: true, action: parsed.action, data: {} });
      }
      return jsonResponse({
        config: { company: { name: "sourdough-main", max_parallel_agents: 4 }, sandbox: { image: "sourdough-agent:dev" }, repo: { publish_mode: "review" } },
        base_hash: "hash-v1",
        json_schema: {},
        env_overrides: {},
        backend_health: {},
        shifts: [],
        connectors: [],
        adapters: [],
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Day-0 Founding Wizard")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Found company" }));

    await waitFor(() => {
      expect(screen.getByText(/Executive Direct Line/)).toBeInTheDocument();
    });
    vi.unstubAllGlobals();
  });

  it("handles CAS 409 conflict cleanly on SettingsView PATCH /v1/admin/config", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/healthz")) return jsonResponse({ ok: true, service: "sourdough-server" });
      if (url.endsWith("/v1/admin/status")) {
        return jsonResponse({
          instance_id: "sourdough-main",
          agent_count: 2,
          active_pauses: [],
          repo_backend: "local",
          repo_available: true,
          repo_error: null,
        });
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
        return jsonResponse(
          { code: "version_conflict", detail: "Configuration changed concurrently (stale base_hash)." },
          409,
        );
      }
      if (url.endsWith("/v1/admin/config")) {
        return jsonResponse({
          config: {
            company: { name: "sourdough-main", max_parallel_agents: 4 },
            sandbox: { image: "sourdough-agent:dev" },
            repo: { publish_mode: "review" },
          },
          base_hash: "stale-hash-001",
          json_schema: {},
          env_overrides: {},
          backend_health: {},
        });
      }
      if (url.endsWith("/v1/admin/actions/call")) {
        const parsed = JSON.parse(String(init?.body ?? "{}")) as { action: string };
        return jsonResponse({ ok: true, action: parsed.action, data: {} });
      }
      return jsonResponse({ shifts: [], connectors: [], adapters: [] });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Overview" })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Connectors & Settings", hidden: true }));
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "Settings" })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("tab", { name: "Settings" }));
    fireEvent.click(screen.getByRole("button", { name: "Save settings (CAS)" }));

    await waitFor(() => {
      expect(screen.getByText("CAS Version Conflict (HTTP 409)")).toBeInTheDocument();
    });
    vi.unstubAllGlobals();
  });
});
