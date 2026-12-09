import { Button, ToastViewport, Yogurt } from "@openboa/yogurt";
import { useEffect, useRef } from "react";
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

  let content = <CompanyWorkspace />;
  let topbarAction: React.ReactNode = null;
  let fillHeight = false;

  switch (activeRoute.kind) {
    case "company":
      content = <CompanyWorkspace initialTab={activeRoute.tab} initialMode={activeRoute.mode} />;
      fillHeight = true;
      break;
    case "decisions":
      content = <BriefingsWorkspace />;
      fillHeight = true;
      topbarAction = (
        <Button size="compact" emphasis="soft" onClick={() => openDirectCeo()}>
          Direct CEO
        </Button>
      );
      break;
    case "missions":
      content = <WorkWorkspace />;
      fillHeight = true;
      topbarAction = (
        <Button size="compact" emphasis="soft" onClick={() => openWorkNew()}>
          New Initiative
        </Button>
      );
      break;
    case "work_detail":
      content = <WorkDetailPage workId={activeRoute.workId} />;
      fillHeight = true;
      break;
    case "work_new":
      content = <WorkNewPage initialParentId={activeRoute.parentId} />;
      break;
    case "employee":
      content = <EmployeeDeskPage agentId={activeRoute.agentId} initialTab={activeRoute.tab} />;
      fillHeight = true;
      break;
    case "direct_ceo":
      content = <DirectCeoPage prefill={activeRoute.prefill} />;
      fillHeight = true;
      break;
    case "diff_review":
      content = <DiffReviewFullscreen workId={activeRoute.workId} />;
      fillHeight = true;
      break;
    case "shift_trace":
      content = <ShiftTraceFullscreen shiftId={activeRoute.shiftId} />;
      break;
    case "charter":
      content = <CharterAuthorityFullscreen initialAgentId={activeRoute.agentId} />;
      break;
    case "apps":
      content = <AppsWorkspace initialTab={activeRoute.tab} />;
      fillHeight = true;
      topbarAction = (
        <Button size="compact" emphasis="soft" onClick={openConnectApp}>
          Connect app
        </Button>
      );
      break;
    case "app_view":
    case "company_widget":
      content = <ExternalAppWorkspace />;
      topbarAction = (
        <Button size="compact" emphasis="soft" onClick={openConnectApp}>
          Connect app
        </Button>
      );
      break;
    case "app_connect":
      content = <AppConnectPage />;
      break;
    case "app_settings":
      content = (
        <AppSettingsPage
          key={activeRoute.connectorName}
          connectorName={activeRoute.connectorName}
        />
      );
      break;
    case "finance":
      content = <FinanceWorkspace />;
      break;
    case "repo":
      content = <RepositoryWorkspace />;
      fillHeight = true;
      break;
    case "system":
      content = <SystemWorkspace initialSection={activeRoute.section} />;
      fillHeight = true;
      break;
  }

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
