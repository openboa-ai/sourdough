import { lazy, Suspense, useEffect } from "react";
import { Badge, Button, Card, Inline, PageHeader, Result, Skeleton, Stack, Text } from "@openboa/yogurt";
import { Yogurt } from "@openboa/yogurt/yogurt";
import type { TradingDeskProjection } from "./api/types";
import { useProjection } from "./api/useProjection";
import { AppErrorBoundary } from "./components/AppErrorBoundary";
import { AppShell } from "./components/AppShell";
import {
  resolveActiveDomainModules,
  resolveHomeMode,
  type DomainModuleDefinition,
} from "./domains/registry";
import {
  AppProvider,
  decodeSingleSegment,
  splitRoute,
  useControlPlane,
  usePreferences,
  useRouter,
} from "./state/store";

const AgentDetailView = lazy(() =>
  import("./views/AgentDetailView").then((m) => ({ default: m.AgentDetailView }))
);
const AgentsActivityView = lazy(() =>
  import("./views/AgentsActivityView").then((m) => ({ default: m.AgentsActivityView }))
);
const ApprovalsView = lazy(() =>
  import("./views/ApprovalsView").then((m) => ({ default: m.ApprovalsView }))
);
const FinanceView = lazy(() =>
  import("./features/company/FinanceView").then((m) => ({ default: m.FinanceView }))
);
const OrgReportsView = lazy(() =>
  import("./features/company/OrgReportsView").then((m) => ({ default: m.OrgReportsView }))
);
const RestrictionsView = lazy(() =>
  import("./features/company/RestrictionsView").then((m) => ({ default: m.RestrictionsView }))
);
const MessagesView = lazy(() =>
  import("./views/MessagesView").then((m) => ({ default: m.MessagesView }))
);
const SettingsView = lazy(() =>
  import("./views/SettingsView").then((m) => ({ default: m.SettingsView }))
);
const BootstrapView = lazy(() =>
  import("./features/system/BootstrapView").then((m) => ({ default: m.BootstrapView }))
);
const SystemSafetyView = lazy(() =>
  import("./features/system/SystemSafetyView").then((m) => ({ default: m.SystemSafetyView }))
);
const SystemAuditView = lazy(() =>
  import("./features/system/SystemAuditView").then((m) => ({ default: m.SystemAuditView }))
);
const SystemEvalsView = lazy(() =>
  import("./features/system/SystemEvalsView").then((m) => ({ default: m.SystemEvalsView }))
);
const OrderTraceView = lazy(() =>
  import("./views/trading/OrderTraceView").then((m) => ({ default: m.OrderTraceView }))
);
const StrategiesView = lazy(() =>
  import("./views/trading/StrategiesView").then((m) => ({ default: m.StrategiesView }))
);
const TradingDeskView = lazy(() =>
  import("./views/trading/TradingDeskView").then((m) => ({ default: m.TradingDeskView }))
);

function resolvePageTitle(path: string, search: URLSearchParams): string {
  if (path === "/trading/live") return "Live Trading";
  if (path === "/trading/paper") return "Paper Trading";
  if (path === "/trading/strategies") return "Strategies";
  if (path.startsWith("/orders/")) return "Order Trace";
  if (path === "/approvals" || path.startsWith("/approvals/")) return "Approvals";
  if (path === "/agents") return "Agents";
  if (path.startsWith("/agents/")) return "Agent Desk";
  if (path === "/messages") return "Messages";
  if (path === "/finance") return "Finance";
  if (path === "/reports") return "Reports";
  if (path === "/controls") return "Controls";
  if (path === "/backups") return "Backups";
  if (path === "/evals") return "Learning & Evals";
  if (path === "/daemon") return "Daemon";
  if (path === "/audit") {
    const tab = search.get("tab");
    if (tab === "evals") return "Learning & Evals";
    if (tab === "daemon") return "Daemon";
    return "Audit Log";
  }
  if (path === "/settings") return "Settings";
  if (path === "/bootstrap") return "Bootstrap";
  return "Sourdough";
}

function SmartDeskLanding() {
  const { navigate } = useRouter();
  const { data, loading, error } = useProjection<TradingDeskProjection>(
    "trading-desk?environment=live"
  );

  useEffect(() => {
    if (loading) return;
    if (data && data.governance.company_live !== null) {
      navigate("/trading/live", { replace: true });
    } else if (data || error) {
      navigate("/trading/paper", { replace: true });
    }
  }, [data, error, loading, navigate]);

  return <Skeleton label="Opening active trading desk" lines={5} />;
}

function CompanyOverviewView({ modules }: { modules: DomainModuleDefinition[] }) {
  const { navigate } = useRouter();
  const { meta } = useControlPlane();
  return (
    <Stack gap={12}>
      <PageHeader
        title="Overview"
        detail={`${modules.length} active business modules mounted on Company OS`}
      />
      <div className="sd-tier-grid">
        {modules.map((mod) => (
          <Card
            key={mod.id}
            variant="raised"
            density="compact"
            title={mod.label}
            description={mod.description}
            headerAction={
              <Badge tone="success" variant="soft" dot={false}>
                Active
              </Badge>
            }
          >
            <Inline gap={8} wrap>
              {mod.navItems.map((item) => (
                <Button
                  key={item.id}
                  emphasis="soft"
                  size="compact"
                  shape="pill"
                  onClick={() => navigate(item.path)}
                >
                  {item.label}
                </Button>
              ))}
            </Inline>
          </Card>
        ))}
      </div>
      {meta ? (
        <Text variant="meta">
          {meta.company_name?.trim() || meta.company_id} · Charter {meta.charter_revision}
        </Text>
      ) : null}
    </Stack>
  );
}

function RouteSwitch() {
  const { route, routeSearchParams, navigate } = useRouter();
  const { meta } = useControlPlane();
  const { pathname: path } = splitRoute(route);
  const activeModules = resolveActiveDomainModules(meta?.active_domains);
  const homeMode = resolveHomeMode(activeModules);
  const tradingActive = activeModules.some((m) => m.id === "trading");

  // Keep native desktop NSWindow.title and browser tab title synchronized.
  useEffect(() => {
    const screen = resolvePageTitle(path, routeSearchParams);
    const co = meta?.company_name?.trim() || "Sourdough";
    document.title = screen === co ? co : `${screen} — ${co}`;
  }, [path, routeSearchParams, meta?.company_name]);

  useEffect(() => {
    if (
      meta &&
      !meta.board_access.bootstrap_locked &&
      homeMode === "core_only" &&
      (path === "/" || path === "/bootstrap")
    ) {
      navigate("/agents", { replace: true });
    }
  }, [meta, homeMode, path, navigate]);

  // Preserve deep-link compatibility for legacy /audit?tab=evals and /audit?tab=daemon URLs.
  useEffect(() => {
    if (path !== "/audit") return;
    const rawTab = routeSearchParams.get("tab");
    if (rawTab === "evals") {
      navigate("/evals", { replace: true });
    } else if (rawTab === "daemon") {
      navigate("/daemon", { replace: true });
    }
  }, [path, routeSearchParams, navigate]);

  if (meta?.board_access.bootstrap_locked || (!meta && path === "/bootstrap")) {
    return <BootstrapView />;
  }
  if (!meta) {
    return <Skeleton label="Connecting to local control plane" lines={5} />;
  }
  if (path === "/bootstrap" || path === "/") {
    if (homeMode === "multi_overview") {
      return <CompanyOverviewView modules={activeModules} />;
    }
    if (homeMode === "core_only") {
      return <AgentsActivityView />;
    }
    return <SmartDeskLanding />;
  }
  if (tradingActive && path === "/trading/live") {
    return <TradingDeskView mode="live" />;
  }
  if (tradingActive && path === "/trading/paper") {
    return <TradingDeskView mode="paper" />;
  }
  const orderId = tradingActive ? decodeSingleSegment(path, "/orders/") : null;
  if (orderId) {
    return <OrderTraceView orderId={orderId} />;
  }
  if (tradingActive && path === "/trading/strategies") {
    return <StrategiesView />;
  }
  if (path === "/approvals" || decodeSingleSegment(path, "/approvals/") !== null) {
    return <ApprovalsView />;
  }
  if (path === "/agents") {
    return <AgentsActivityView />;
  }
  const agentId = decodeSingleSegment(path, "/agents/");
  if (agentId) {
    return <AgentDetailView agentId={agentId} />;
  }
  if (path === "/messages") {
    return <MessagesView />;
  }
  if (path === "/finance") {
    return <FinanceView />;
  }
  if (path === "/reports") {
    return <OrgReportsView />;
  }
  if (path === "/controls") {
    return <RestrictionsView />;
  }
  if (path === "/backups") {
    return <SystemSafetyView />;
  }
  if (path === "/audit") {
    const rawTab = routeSearchParams.get("tab");
    if (rawTab === "evals") return <SystemEvalsView />;
    if (rawTab === "daemon") return <SystemAuditView mode="daemon" />;
    return <SystemAuditView mode="audit" />;
  }
  if (path === "/evals") {
    return <SystemEvalsView />;
  }
  if (path === "/daemon") {
    return <SystemAuditView mode="daemon" />;
  }
  if (path === "/settings") {
    return <SettingsView />;
  }
  return (
    <Result
      title="Page not found"
      action={
        <Button
          emphasis="soft"
          shape="pill"
          onClick={() => navigate(homeMode === "core_only" ? "/agents" : "/")}
        >
          Back to Home
        </Button>
      }
    >
      No Board Client screen matches {path}.
    </Result>
  );
}

function YogurtStage() {
  const { appearance, material } = usePreferences();
  const { routePathname } = useRouter();
  return (
    <Yogurt appearance={appearance} material={material} className="sd-stage">
      <AppShell>
        <AppErrorBoundary resetKey={routePathname}>
          <Suspense fallback={<Skeleton label="Loading screen" lines={5} />}>
            <RouteSwitch />
          </Suspense>
        </AppErrorBoundary>
      </AppShell>
    </Yogurt>
  );
}

export function App() {
  return (
    <AppProvider>
      <YogurtStage />
    </AppProvider>
  );
}
