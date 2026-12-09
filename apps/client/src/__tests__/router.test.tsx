import { Button } from "@openboa/yogurt";
import { createMemoryHistory } from "@tanstack/react-router";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Route } from "../api/types";
import { useShellShortcuts } from "../components/shell/useShellShortcuts";
import {
  createSourdoughRouter,
  navigateSourdoughRouter,
  readOAuthCallbackLocation,
  readRouterRouteStack,
  readRouterSearch,
} from "../router/router";
import {
  extractOAuthCallback,
  locationToRoute,
  parseSourdoughSearch,
  resolveInitialRouteStack,
  routeToLocation,
  stringifySourdoughSearch,
  validateRootSearch,
} from "../router/routes";
import { useWindowEvent } from "../state/browserSync";
import { removeAllManagedQueries, removeSecondaryQueries } from "../state/queries/sseInvalidation";
import {
  createSourdoughQueryClient,
  DIFF_REVIEW_QUERY_ROOT,
  SHIFT_TRACE_QUERY_ROOT,
  sliceQueryKey,
} from "../state/queryKeys";
import { UiStateProvider, useUiState } from "../state/uiStateStore";

function DockShortcutHarness({
  dockOpen,
  goBack,
  onCloseDock,
}: {
  dockOpen: boolean;
  goBack: () => void;
  onCloseDock: () => void;
}) {
  useShellShortcuts({
    canGoBack: true,
    goBack,
    goForward: () => undefined,
    setWorkspace: () => undefined,
    onToggleSidebar: () => undefined,
    onTogglePalette: () => undefined,
    onToggleShortcuts: () => undefined,
    modalOpen: false,
  });

  useWindowEvent(
    "keydown",
    (e) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      e.stopPropagation();
      onCloseDock();
    },
    { enabled: dockOpen, capture: true },
  );

  return <div data-testid="dock-state">{dockOpen ? "open" : "closed"}</div>;
}

function RouteProbe() {
  const { activeRoute, workspace, canGoBack, canGoForward, pushRoute, goBack, goForward } =
    useUiState();
  return (
    <div>
      <span data-testid="route-json">{JSON.stringify(activeRoute)}</span>
      <span data-testid="workspace">{workspace}</span>
      <span data-testid="back">{String(canGoBack)}</span>
      <span data-testid="forward">{String(canGoForward)}</span>
      <Button onClick={() => pushRoute({ kind: "work_detail", workId: "work-42" })}>
        open-work
      </Button>
      <Button onClick={() => goBack()}>go-back</Button>
      <Button onClick={() => goForward()}>go-forward</Button>
    </div>
  );
}

describe("TanStack Router spine (src/router/)", () => {
  it("round-trips every canonical Route variant through @tanstack/react-router memory history", () => {
    const router = createSourdoughRouter(createMemoryHistory({ initialEntries: ["/"] }));
    const samples: Route[] = [
      { kind: "company", tab: "readiness", mode: "grid" },
      { kind: "decisions", mode: "updates", selectedId: "brief-7" },
      { kind: "missions", view: "dag" },
      { kind: "work_detail", workId: "work-101" },
      { kind: "work_new", parentId: "work-parent" },
      { kind: "employee", agentId: "agent-alpha", tab: "authority" },
      { kind: "direct_ceo" },
      { kind: "diff_review", workId: "work-diff-9" },
      { kind: "shift_trace", shiftId: "shift-55", agentId: "agent-alpha" },
      { kind: "charter", agentId: "agent-alpha" },
      { kind: "apps", tab: "outbox" },
      { kind: "app_connect" },
      { kind: "app_settings", connectorName: "github" },
      { kind: "app_view", connectorName: "github", viewId: "pull-requests" },
      { kind: "company_widget", widgetPath: "widgets/dashboard.html" },
      { kind: "finance" },
      { kind: "repo", path: "README.md", mode: "history", filter: "docs" },
      { kind: "system", section: "audit" },
    ];

    for (const expected of samples) {
      navigateSourdoughRouter(router, expected);
      const loc = router.history.location;
      const decoded = locationToRoute(loc.pathname, readRouterSearch(router));
      expect(decoded).toEqual(expected);
    }
  });

  it("preserves leading-zero OAuth codes and state strings losslessly without JSON coercion", () => {
    const raw = parseSourdoughSearch("?code=001234&state=009876&connector=github&theme=dark");
    expect(raw).toEqual({
      code: "001234",
      state: "009876",
      connector: "github",
      theme: "dark",
    });

    const validated = validateRootSearch(raw);
    expect(validated).toEqual({
      code: "001234",
      state: "009876",
      connector: "github",
      theme: "dark",
    });

    const serialized = stringifySourdoughSearch(validated);
    expect(parseSourdoughSearch(serialized)).toEqual(raw);

    const callback = extractOAuthCallback("/oauth/callback", validated);
    expect(callback).toEqual({
      pathname: "/oauth/callback",
      connector: "github",
      code: "001234",
      state: "009876",
    });

    const router = createSourdoughRouter(
      createMemoryHistory({
        initialEntries: ["/oauth/callback?code=001234&state=009876"],
      }),
    );
    expect(readOAuthCallbackLocation(router)).toEqual({
      pathname: "/oauth/callback",
      connector: null,
      code: "001234",
      state: "009876",
    });
  });

  it("resolves legacy query URLs, promoted system/apps routes, and unknown path fallback cleanly", () => {
    expect(resolveInitialRouteStack("?ws=flow")).toEqual([{ kind: "missions", view: "dag" }]);
    expect(resolveInitialRouteStack("?ws=system&section=apps&tab=outbox")).toEqual([
      { kind: "apps", tab: "outbox" },
    ]);
    expect(resolveInitialRouteStack("?widget=apps/scorecard.html")).toEqual([
      { kind: "apps", tab: "views" },
      { kind: "company_widget", widgetPath: "apps/scorecard.html" },
    ]);
    expect(resolveInitialRouteStack("/unknown/path/segment")).toEqual([{ kind: "company" }]);

    const loc = routeToLocation({ kind: "work_detail", workId: "w-1" });
    expect(loc).toEqual({ to: "/work/$workId", params: { workId: "w-1" }, search: {} });
  });

  it("synchronizes UiStateProvider with an injected TanStack Router across push and browser back/forward", () => {
    const history = createMemoryHistory({ initialEntries: ["/missions?view=board"] });
    const router = createSourdoughRouter(history);

    render(
      <UiStateProvider router={router}>
        <RouteProbe />
      </UiStateProvider>,
    );

    expect(JSON.parse(screen.getByTestId("route-json").textContent ?? "{}")).toEqual({
      kind: "missions",
      view: "board",
    });
    expect(screen.getByTestId("workspace").textContent).toBe("missions");

    act(() => {
      screen.getByText("open-work").click();
    });
    expect(router.history.location.pathname).toBe("/work/work-42");
    expect(readRouterRouteStack(router)).toEqual([
      { kind: "missions" },
      { kind: "work_detail", workId: "work-42" },
    ]);
    expect(screen.getByTestId("back").textContent).toBe("true");

    act(() => {
      history.back();
    });
    expect(JSON.parse(screen.getByTestId("route-json").textContent ?? "{}")).toEqual({
      kind: "missions",
      view: "board",
    });
    expect(screen.getByTestId("forward").textContent).toBe("true");

    act(() => {
      history.forward();
    });
    expect(JSON.parse(screen.getByTestId("route-json").textContent ?? "{}")).toEqual({
      kind: "work_detail",
      workId: "work-42",
    });
  });

  it("prevents shell Escape goBack when a capture-phase dock listener intercepts Escape first", () => {
    const goBack = vi.fn();
    const onCloseDock = vi.fn();

    const { rerender } = render(
      <DockShortcutHarness dockOpen={true} goBack={goBack} onCloseDock={onCloseDock} />,
    );

    // First Escape closes ONLY the dock without invoking shell goBack().
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onCloseDock).toHaveBeenCalledTimes(1);
    expect(goBack).not.toHaveBeenCalled();

    // Once the dock is closed, Escape falls through to shell goBack().
    rerender(<DockShortcutHarness dockOpen={false} goBack={goBack} onCloseDock={onCloseDock} />);
    fireEvent.keyDown(window, { key: "Escape" });
    expect(goBack).toHaveBeenCalledTimes(1);
  });

  it("purges all inspector and secondary caches under the sourdough namespace on instance switch and disconnect", () => {
    const qc = createSourdoughQueryClient();
    const statusKey = sliceQueryKey("status");
    const traceKey = [...SHIFT_TRACE_QUERY_ROOT, "http://company-a:8080", "inst-a", "sh-1"];
    const diffKey = [...DIFF_REVIEW_QUERY_ROOT, "http://company-a:8080", "inst-a", "w-1", "main"];
    const futureSecondaryKey = ["sourdough", "custom-inspector", "http://company-a:8080", "inst-a"];

    qc.setQueryData(statusKey, { instance_id: "inst-a" });
    qc.setQueryData(traceKey, { secret: "company-a-trace" });
    qc.setQueryData(diffKey, { secret: "company-a-diff" });
    qc.setQueryData(futureSecondaryKey, { secret: "company-a-custom" });

    // Instance switch purges every non-snapshot query while retaining status snapshot.
    removeSecondaryQueries(qc);
    expect(qc.getQueryData(statusKey)).toEqual({ instance_id: "inst-a" });
    expect(qc.getQueryData(traceKey)).toBeUndefined();
    expect(qc.getQueryData(diffKey)).toBeUndefined();
    expect(qc.getQueryData(futureSecondaryKey)).toBeUndefined();

    // Disconnect purges the entire sourdough cache including status snapshot.
    qc.setQueryData(traceKey, { secret: "company-a-trace-2" });
    removeAllManagedQueries(qc);
    expect(qc.getQueryData(statusKey)).toBeUndefined();
    expect(qc.getQueryData(traceKey)).toBeUndefined();
  });
});
