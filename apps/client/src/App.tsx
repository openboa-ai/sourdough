import { Yogurt } from "@openboa/yogurt/yogurt";
import { AppShell } from "./components/AppShell";
import { ConnectionScreen } from "./components/ConnectionScreen";
import { FoundingWizard } from "./components/FoundingWizard";
import { CompanyProvider, useCompany } from "./state/companyStore";
import { ChannelsWorkspace } from "./workspaces/ChannelsWorkspace";
import { ConnectorsSettingsWorkspace } from "./workspaces/ConnectorsSettingsWorkspace";
import { FinanceWorkspace } from "./workspaces/FinanceWorkspace";
import { OverviewWorkspace } from "./workspaces/OverviewWorkspace";
import { TeamRepoWorkspace } from "./workspaces/TeamRepoWorkspace";
import { WorkWorkspace } from "./workspaces/WorkWorkspace";

function ActiveWorkspace() {
  const { workspace } = useCompany();
  switch (workspace) {
    case "channels":
      return <ChannelsWorkspace />;
    case "work":
      return <WorkWorkspace />;
    case "team":
      return <TeamRepoWorkspace />;
    case "finance":
      return <FinanceWorkspace />;
    case "connectors":
      return <ConnectorsSettingsWorkspace />;
    default:
      return <OverviewWorkspace />;
  }
}

function BoardClientRoot() {
  const { appearance, connected, data } = useCompany();

  return (
    <Yogurt appearance={appearance} material="neutral">
      {!connected ? (
        <ConnectionScreen />
      ) : data.status && data.status.agent_count === 0 ? (
        <FoundingWizard />
      ) : (
        <AppShell>
          <ActiveWorkspace />
        </AppShell>
      )}
    </Yogurt>
  );
}

export function App() {
  return (
    <CompanyProvider>
      <BoardClientRoot />
    </CompanyProvider>
  );
}
