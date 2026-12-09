import {
  createBrowserHistory,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  type RouterHistory,
} from "@tanstack/react-router";
import type { Route } from "../api/types";
import {
  extractOAuthCallback,
  type OAuthCallbackLocation,
  parseSourdoughSearch,
  type RootSearch,
  resolveRouteStackFromLocation,
  routeToLocation,
  stringifySourdoughSearch,
  validateRootSearch,
} from "./routes";

const rootRoute = createRootRoute({
  validateSearch: validateRootSearch,
});

const companyRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
});

const decisionsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/decisions",
});

const missionsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/missions",
});

const workDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/work/$workId",
});

const workNewRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/work/new",
});

const employeeRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/employees/$agentId",
});

const directCeoRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/ceo",
});

const diffReviewRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/diff/$workId",
});

const shiftTraceRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/shifts/$shiftId",
});

const charterRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/charter",
});

const appsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/apps",
});

const appConnectRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/apps/connect",
});

const appSettingsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/apps/$connectorName/settings",
});

const appViewRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/apps/$connectorName/views/$viewId",
});

const companyWidgetRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/apps/widgets/$widgetPath",
});

const financeRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/finance",
});

const repoRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/repo",
});

const systemRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/system",
});

const oauthCallbackRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/oauth/callback",
});

const fallbackRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "$",
});

export const sourdoughRouteTree = rootRoute.addChildren([
  companyRoute,
  decisionsRoute,
  missionsRoute,
  workNewRoute,
  workDetailRoute,
  employeeRoute,
  directCeoRoute,
  diffReviewRoute,
  shiftTraceRoute,
  charterRoute,
  appsRoute,
  appConnectRoute,
  appSettingsRoute,
  appViewRoute,
  companyWidgetRoute,
  financeRoute,
  repoRoute,
  systemRoute,
  oauthCallbackRoute,
  fallbackRoute,
]);

export function readCurrentWindowHref(): string {
  if (typeof window === "undefined") return "/";
  return `${window.location.pathname}${window.location.search}${window.location.hash}` || "/";
}

export function createSourdoughRouter(initialHistory?: RouterHistory) {
  const hasWindow = typeof window !== "undefined";
  const history =
    initialHistory ??
    (hasWindow ? createBrowserHistory() : createMemoryHistory({ initialEntries: ["/"] }));
  const origin =
    hasWindow && window.origin && window.origin !== "null" ? window.origin : "http://localhost";

  return createRouter({
    routeTree: sourdoughRouteTree,
    history,
    origin,
    isServer: false,
    parseSearch: parseSourdoughSearch,
    stringifySearch: stringifySourdoughSearch,
    defaultNotFoundComponent: () => null,
  });
}

export type SourdoughRouter = ReturnType<typeof createSourdoughRouter>;

export function navigateSourdoughRouter(
  router: SourdoughRouter,
  route: Route,
  options?: { replace?: boolean },
): void {
  const replace = options?.replace ?? false;
  const location = routeToLocation(route);
  switch (location.to) {
    case "/work/$workId":
    case "/diff/$workId":
      void router.navigate({
        to: location.to,
        params: location.params,
        search: location.search,
        replace,
      });
      break;
    case "/employees/$agentId":
      void router.navigate({
        to: location.to,
        params: location.params,
        search: location.search,
        replace,
      });
      break;
    case "/shifts/$shiftId":
      void router.navigate({
        to: location.to,
        params: location.params,
        search: location.search,
        replace,
      });
      break;
    case "/apps/$connectorName/settings":
      void router.navigate({
        to: location.to,
        params: location.params,
        search: location.search,
        replace,
      });
      break;
    case "/apps/$connectorName/views/$viewId":
      void router.navigate({
        to: location.to,
        params: location.params,
        search: location.search,
        replace,
      });
      break;
    case "/apps/widgets/$widgetPath":
      void router.navigate({
        to: location.to,
        params: location.params,
        search: location.search,
        replace,
      });
      break;
    default:
      void router.navigate({
        to: location.to,
        search: location.search,
        replace,
      });
      break;
  }
  router.history.flush();
}

export function readRouterSearch(router: SourdoughRouter): RootSearch {
  return validateRootSearch(parseSourdoughSearch(router.history.location.search));
}

export function readRouterRouteStack(router: SourdoughRouter): Route[] {
  const loc = router.history.location;
  const search = validateRootSearch(parseSourdoughSearch(loc.search));
  return resolveRouteStackFromLocation(loc.pathname, search);
}

export function readOAuthCallbackLocation(router: SourdoughRouter): OAuthCallbackLocation | null {
  const loc = router.history.location;
  const search = validateRootSearch(parseSourdoughSearch(loc.search));
  return extractOAuthCallback(loc.pathname, search);
}
