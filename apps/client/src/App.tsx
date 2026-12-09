import { Button, ToastViewport, Yogurt } from "@openboa/yogurt";
import { type ReactNode, useEffect, useRef } from "react";
import type { Route } from "./api/types";
import { AppShell } from "./components/AppShell";
import { ConnectionScreen } from "./components/ConnectionScreen";
import { FoundingWizard } from "./components/FoundingWizard";
import { CharterAuthorityFullscreen } from "./components/inspectors/CharterAuthorityFullscreen";
import { DiffReviewFullscreen } from "./components/inspectors/DiffReviewFullscreen";
import { ShiftTraceFullscreen } from "./components/inspectors/ShiftTraceFullscreen";
import { AppConnectPage } from "./pages/AppConnectPage";
import { AppSettingsPage } from "./pages/AppSettingsPage";
import { DirectCeoPage } from "./pages/DirectCeoPage";
import { EmployeeDeskPage } from "./pages/EmployeeDeskPage";
import { WorkDetailPage } from "./pages/WorkDetailPage";
import { WorkNewPage } from "./pages/WorkNewPage";
import { readOAuthCallbackLocation } from "./router/router";
import { CompanyProvider, useCompany } from "./state/companyStore";
import { useSourdoughRouter } from "./state/uiStateStore";
import { AppsWorkspace } from "./workspaces/AppsWorkspace";
import { BriefingsWorkspace } from "./workspaces/BriefingsWorkspace";
import { CompanyWorkspace } from "./workspaces/CompanyWorkspace";
import { ExternalAppWorkspace } from "./workspaces/ExternalAppWorkspace";
import { FinanceWorkspace } from "./workspaces/FinanceWorkspace";
import { RepositoryWorkspace } from "./workspaces/RepositoryWorkspace";
import { SystemWorkspace } from "./workspaces/SystemWorkspace";
import { WorkWorkspace } from "./workspaces/WorkWorkspace";

interface RouteViewSpec {
  content: ReactNode;
  topbarAction: ReactNode;
  fillHeight: boolean;
}

interface RouteActions {
  openDirectCeo: () => void;
  openWorkNew: () => void;
  openConnectApp: () => void;
}

type SubpageRoute = Extract<
  Route,
  {
    kind:
      | "work_detail"
      | "work_new"
      | "employee"
      | "direct_ceo"
      | "diff_review"
      | "shift_trace"
      | "charter"
      | "app_connect"
      | "app_settings";
  }
>;

function resolveSubpageView(activeRoute: SubpageRoute): RouteViewSpec {
  switch (activeRoute.kind) {
    case "work_detail":
      return {
        content: <WorkDetailPage workId={activeRoute.workId} />,
        topbarAction: null,
        fillHeight: true,
      };
    case "work_new":
      return {
        content: (
          <WorkNewPage
            {...(activeRoute.parentId !== undefined
              ? { initialParentId: activeRoute.parentId }
              : {})}
          />
        ),
        topbarAction: null,
        fillHeight: false,
      };
    case "employee":
      return {
        content: (
          <EmployeeDeskPage
            agentId={activeRoute.agentId}
            {...(activeRoute.tab !== undefined ? { initialTab: activeRoute.tab } : {})}
          />
        ),
        topbarAction: null,
        fillHeight: true,
      };
    case "direct_ceo":
      return {
        content: (
          <DirectCeoPage
            {...(activeRoute.prefill !== undefined ? { prefill: activeRoute.prefill } : {})}
          />
        ),
        topbarAction: null,
        fillHeight: true,
      };
    case "diff_review":
      return {
        content: <DiffReviewFullscreen workId={activeRoute.workId} />,
        topbarAction: null,
        fillHeight: true,
      };
    case "shift_trace":
      return {
        content: <ShiftTraceFullscreen shiftId={activeRoute.shiftId} />,
        topbarAction: null,
        fillHeight: false,
      };
    case "charter":
      return {
        content: (
          <CharterAuthorityFullscreen
            {...(activeRoute.agentId !== undefined ? { initialAgentId: activeRoute.agentId } : {})}
          />
        ),
        topbarAction: null,
        fillHeight: false,
      };
    case "app_connect":
      return {
        content: <AppConnectPage />,
        topbarAction: null,
        fillHeight: false,
      };
    case "app_settings":
      return {
        content: (
          <AppSettingsPage
            key={activeRoute.connectorName}
            connectorName={activeRoute.connectorName}
          />
        ),
        topbarAction: null,
        fillHeight: false,
      };
  }
}

function resolveRouteView(activeRoute: Route, actions: RouteActions): RouteViewSpec {
  switch (activeRoute.kind) {
    case "company":
      return {
        content: (
          <CompanyWorkspace
            {...(activeRoute.tab !== undefined ? { initialTab: activeRoute.tab } : {})}
            {...(activeRoute.mode !== undefined ? { initialMode: activeRoute.mode } : {})}
          />
        ),
        topbarAction: null,
        fillHeight: true,
      };
    case "decisions":
      return {
        content: <BriefingsWorkspace />,
        fillHeight: true,
        topbarAction: (
          <Button size="compact" emphasis="soft" onClick={() => actions.openDirectCeo()}>
            Direct CEO
          </Button>
        ),
      };
    case "missions":
      return {
        content: <WorkWorkspace />,
        fillHeight: true,
        topbarAction: (
          <Button size="compact" emphasis="soft" onClick={() => actions.openWorkNew()}>
            New Initiative
          </Button>
        ),
      };
    case "apps":
      return {
        content: (
          <AppsWorkspace
            {...(activeRoute.tab !== undefined ? { initialTab: activeRoute.tab } : {})}
          />
        ),
        fillHeight: true,
        topbarAction: (
          <Button size="compact" emphasis="soft" onClick={actions.openConnectApp}>
            Connect app
          </Button>
        ),
      };
    case "app_view":
    case "company_widget":
      return {
        content: <ExternalAppWorkspace />,
        fillHeight: false,
        topbarAction: (
          <Button size="compact" emphasis="soft" onClick={actions.openConnectApp}>
            Connect app
          </Button>
        ),
      };
    case "finance":
      return {
        content: <FinanceWorkspace />,
        topbarAction: null,
        fillHeight: false,
      };
    case "repo":
      return {
        content: <RepositoryWorkspace />,
        topbarAction: null,
        fillHeight: true,
      };
    case "system":
      return {
        content: (
          <SystemWorkspace
            {...(activeRoute.section !== undefined ? { initialSection: activeRoute.section } : {})}
          />
        ),
        topbarAction: null,
        fillHeight: true,
      };
    default:
      return resolveSubpageView(activeRoute);
  }
}

function RoutedClient() {
  const {
    appearance,
    connected,
    client,
    activeRoute,
    data,
    toaster,
    replaceRoute,
    openDirectCeo,
    openWorkNew,
    openConnectApp,
    openAppView,
    refreshAll,
    pushToast,
  } = useCompany();
  const router = useSourdoughRouter();

  const oauthHandledRef = useRef<string | null>(null);
  useEffect(() => {
    if (!connected || !client) return;
    const oauth = readOAuthCallbackLocation(router);
    if (!oauth) return;
    const { pathname, connector, code, state } = oauth;
    const fingerprint = `${connector ?? "__state__"}:${state}`;
    if (oauthHandledRef.current === fingerprint) return;
    oauthHandledRef.current = fingerprint;
    const origin = typeof window !== "undefined" ? window.location.origin : router.origin;
    const fixedRedirectUri = `${origin}${pathname}`;
    const call = connector
      ? client.callbackConnectorOauth(connector, {
          code,
          state,
          redirect_uri: `${fixedRedirectUri}?connector=${encodeURIComponent(connector)}`,
        })
      : client.callbackConnectorOauthByState({
          code,
          state,
          redirect_uri: fixedRedirectUri,
        });
    void call
      .then(async (res) => {
        const resolvedName = res.name || connector || "";
        pushToast(`Authorized OAuth connection for '${resolvedName}'.`);
        replaceRoute({ kind: "company" });
        await refreshAll();
        if (resolvedName) {
          openAppView(resolvedName, "__summary__");
        }
      })
      .catch((err: unknown) => {
        pushToast(err instanceof Error ? err.message : "OAuth callback failed.");
        replaceRoute({ kind: "company" });
      });
  }, [connected, client, router, replaceRoute, pushToast, refreshAll, openAppView]);

  const needsFounding = connected && data.status !== null && data.status.agent_count === 0;
  const { content, topbarAction, fillHeight } = resolveRouteView(activeRoute, {
    openDirectCeo,
    openWorkNew,
    openConnectApp,
  });

  return (
    <Yogurt appearance={appearance} material="neutral" density="compact">
      {!connected ? (
        <ConnectionScreen />
      ) : needsFounding ? (
        <FoundingWizard />
      ) : (
        <AppShell topbarAction={topbarAction} fillHeight={fillHeight}>
          {content}
        </AppShell>
      )}
      <ToastViewport toaster={toaster} label="Notifications" />
    </Yogurt>
  );
}

export function App() {
  return (
    <CompanyProvider>
      <RoutedClient />
    </CompanyProvider>
  );
}
