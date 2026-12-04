import { render, screen, fireEvent } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Yogurt } from "@openboa/yogurt/yogurt";
import { ViewBlockRenderer } from "../external/ViewBlockRenderer";

describe("REQ-UI-09 generic ADR-28 ViewBlockRenderer", () => {
  it("renders metrics, table, series, and json layouts plus stale-while-error indicator", () => {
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

    rerender(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Records Table"
          view={{
            connector: "crm",
            view_id: "deals",
            layout: "table",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: { rows: [{ id: "1", account: "Acme", stage: "open" }] },
          }}
          onRefresh={onRefresh}
        />
      </Yogurt>,
    );
    expect(screen.getByText("Acme")).toBeInTheDocument();

    rerender(
      <Yogurt appearance="light">
        <ViewBlockRenderer
          title="Latency Series"
          view={{
            connector: "ops",
            view_id: "latency",
            layout: "series",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: {
              series_name: "p95",
              unit: "ms",
              points: [
                { id: "t1", label: "09:00", value: 42 },
                { id: "t2", label: "10:00", value: 55 },
              ],
            },
          }}
          onRefresh={onRefresh}
        />
      </Yogurt>,
    );
    expect(screen.getByText("p95 (ms)")).toBeInTheDocument();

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
});
