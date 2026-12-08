import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Yogurt } from "@openboa/yogurt/yogurt";
import type { LoadedRepoWidget } from "../api/types";
import { CompanyWidgetView } from "../connectors/CompanyWidgetView";

const mockUseCompany = vi.fn();

vi.mock("../state/companyStore", () => ({
  useCompany: () => mockUseCompany(),
}));

describe("CompanyWidgetView manifest invalidation", () => {
  it("re-renders when a published update changes the widget manifest blocks without changing id/path", async () => {
    const renderAppView = vi
      .fn()
      .mockResolvedValueOnce({
        id: "ops",
        path: "company/widgets/ops.json",
        title: "Ops",
        description: "",
        refresh_seconds: null,
        parse_error: null,
        rendered_at_ns: 1,
        blocks: [
          {
            id: "b1",
            title: "Panel V1",
            layout: "metrics",
            span: null,
            source_kind: "core_metric",
            source_label: "core:scorecard",
            connector: null,
            view_id: null,
            cached_at_ns: 1,
            stale: false,
            data: { items: [{ label: "Version", value: "v1" }] },
            error: null,
            error_code: null,
            error_hint: null,
          },
        ],
      })
      .mockResolvedValueOnce({
        id: "ops",
        path: "company/widgets/ops.json",
        title: "Ops",
        description: "",
        refresh_seconds: null,
        parse_error: null,
        rendered_at_ns: 2,
        blocks: [
          {
            id: "b2",
            title: "Panel V2",
            layout: "metrics",
            span: null,
            source_kind: "core_metric",
            source_label: "core:work_summary",
            connector: null,
            view_id: null,
            cached_at_ns: 2,
            stale: false,
            data: { items: [{ label: "Version", value: "v2" }] },
            error: null,
            error_code: null,
            error_hint: null,
          },
        ],
      });

    const widgetV1: LoadedRepoWidget = {
      id: "ops",
      path: "company/widgets/ops.json",
      title: "Ops",
      description: "",
      manifest: {
        version: 1,
        id: "ops",
        title: "Ops",
        blocks: [
          {
            id: "b1",
            title: "Panel V1",
            layout: "metrics",
            source: { kind: "core_metric", metric: "scorecard" },
          },
        ],
      },
    };
    const widgetV2: LoadedRepoWidget = {
      ...widgetV1,
      manifest: {
        version: 1,
        id: "ops",
        title: "Ops",
        blocks: [
          {
            id: "b2",
            title: "Panel V2",
            layout: "metrics",
            source: { kind: "core_metric", metric: "work_summary" },
          },
        ],
      },
    };

    mockUseCompany.mockReturnValue({
      client: { renderAppView },
      data: { status: { instance_id: "inst-1" }, repoWidgets: [widgetV1] },
      openRepoFile: vi.fn(),
    });

    const { rerender } = render(
      <Yogurt appearance="light">
        <CompanyWidgetView widgetPath="company/widgets/ops.json" />
      </Yogurt>,
    );

    await waitFor(() => expect(screen.getByText("Panel V1")).toBeInTheDocument());
    expect(renderAppView).toHaveBeenCalledTimes(1);

    mockUseCompany.mockReturnValue({
      client: { renderAppView },
      data: { status: { instance_id: "inst-1" }, repoWidgets: [widgetV2] },
      openRepoFile: vi.fn(),
    });
    rerender(
      <Yogurt appearance="light">
        <CompanyWidgetView widgetPath="company/widgets/ops.json" />
      </Yogurt>,
    );

    await waitFor(() => expect(screen.getByText("Panel V2")).toBeInTheDocument());
    expect(renderAppView).toHaveBeenCalledTimes(2);
  });
});
