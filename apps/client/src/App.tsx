import { useState } from "react";
import { Button, Yogurt } from "@openboa/yogurt";
import { AppShell } from "./components/AppShell";
import { ConnectionScreen } from "./components/ConnectionScreen";
import { FoundingWizard } from "./components/FoundingWizard";
import { CompanyProvider, useCompany } from "./state/companyStore";
import { BriefingsWorkspace } from "./workspaces/BriefingsWorkspace";
import { CompanyWorkspace } from "./workspaces/CompanyWorkspace";
import { ExternalAppWorkspace } from "./workspaces/ExternalAppWorkspace";
import { FinanceWorkspace } from "./workspaces/FinanceWorkspace";
import { RepositoryWorkspace } from "./workspaces/RepositoryWorkspace";
import { SystemWorkspace } from "./workspaces/SystemWorkspace";
import { WorkWorkspace } from "./workspaces/WorkWorkspace";

function RoutedClient() {
  const { appearance, connected, workspace, data, openDirectCeo, openConnectApp } = useCompany();
  const [workCreateOpen, setWorkCreateOpen] = useState(false);

  const needsFounding = connected && data.status !== null && data.status.agent_count === 0;

  let content = <CompanyWorkspace />;
  let topbarAction = (
    <Button size="compact" emphasis="filled" tone="brand" onClick={() => openDirectCeo()}>
      Direct CEO
    </Button>
  );
  let fillHeight = false;

  if (workspace === "briefings") {
    content = <BriefingsWorkspace />;
    topbarAction = (
      <Button size="compact" emphasis="filled" tone="brand" onClick={() => openDirectCeo()}>
        Direct CEO
      </Button>
    );
  } else if (workspace === "work") {
    content = (
      <WorkWorkspace createOpen={workCreateOpen} onCreateOpenChange={setWorkCreateOpen} />
    );
    topbarAction = (
      <Button
        size="compact"
        emphasis="filled"
        tone="brand"
        onClick={() => setWorkCreateOpen(true)}
      >
        Delegate goal
      </Button>
    );
  } else if (workspace === "app") {
    content = <ExternalAppWorkspace />;
    topbarAction = (
      <Button size="compact" emphasis="soft" onClick={openConnectApp}>
        Connect app
      </Button>
    );
  } else if (workspace === "finance") {
    content = <FinanceWorkspace />;
  } else if (workspace === "repository") {
    content = <RepositoryWorkspace />;
    fillHeight = true;
  } else if (workspace === "system") {
    content = <SystemWorkspace />;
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
