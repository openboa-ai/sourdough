import { Button, Yogurt } from "@openboa/yogurt";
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
import { CompanyProvider, useCompany } from "./state/companyStore";
import { BriefingsWorkspace } from "./workspaces/BriefingsWorkspace";
import { CompanyWorkspace } from "./workspaces/CompanyWorkspace";
import { ExternalAppWorkspace } from "./workspaces/ExternalAppWorkspace";
import { FinanceWorkspace } from "./workspaces/FinanceWorkspace";
import { FlowWorkspace } from "./workspaces/FlowWorkspace";
import { RepositoryWorkspace } from "./workspaces/RepositoryWorkspace";
import { SystemWorkspace } from "./workspaces/SystemWorkspace";
import { WorkWorkspace } from "./workspaces/WorkWorkspace";

function RoutedClient() {
  const {
    appearance,
    connected,
    activeRoute,
    data,
    openDirectCeo,
    openWorkNew,
    openConnectApp,
  } = useCompany();

  const needsFounding = connected && data.status !== null && data.status.agent_count === 0;

  let content = <CompanyWorkspace />;
  let topbarAction: React.ReactNode = null;
  let fillHeight = false;

  switch (activeRoute.kind) {
    case "company":
      content = <CompanyWorkspace />;
      fillHeight = true;
      break;
    case "flow":
      content = <FlowWorkspace initialTab={activeRoute.tab} />;
      break;
    case "briefings":
      content = <BriefingsWorkspace />;
      fillHeight = true;
      topbarAction = (
        <Button size="compact" emphasis="filled" tone="brand" onClick={() => openDirectCeo()}>
          Direct CEO
        </Button>
      );
      break;
    case "work":
      content = <WorkWorkspace />;
      fillHeight = true;
      topbarAction = (
        <Button size="compact" emphasis="filled" tone="brand" onClick={() => openWorkNew()}>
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
    case "app_view":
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
      content = <AppSettingsPage connectorName={activeRoute.connectorName} />;
      break;
    case "finance":
      content = <FinanceWorkspace />;
      break;
    case "repository":
      content = <RepositoryWorkspace />;
      fillHeight = true;
      break;
    case "system":
      content = <SystemWorkspace initialSection={activeRoute.section} />;
      fillHeight = true;
      break;
  }

  return (
    <Yogurt appearance={appearance} material="neutral">
      {!connected ? (
        <ConnectionScreen />
      ) : needsFounding ? (
        <FoundingWizard />
      ) : (
        <AppShell topbarAction={topbarAction} fillHeight={fillHeight}>
          {content}
        </AppShell>
      )}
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
