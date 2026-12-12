import { SovereignShell } from "./components/SovereignShell";
import { SovereignNodeProvider, useSovereignNode } from "./state/nodeStore";
import { AuditWorkspace } from "./workspaces/AuditWorkspace";
import { BriefingWorkspace } from "./workspaces/BriefingWorkspace";
import { CompanyWorkspace } from "./workspaces/CompanyWorkspace";
import { SettingsWorkspace } from "./workspaces/SettingsWorkspace";
import { WorkWorkspace } from "./workspaces/WorkWorkspace";

function ActiveSurface() {
  const { route, activeCompany } = useSovereignNode();
  const companyKey = activeCompany?.company_id ?? "none";
  if (route.surface === "company") return <CompanyWorkspace key={companyKey} />;
  if (route.surface === "work") return <WorkWorkspace key={companyKey} />;
  if (route.surface === "audit") return <AuditWorkspace key={companyKey} />;
  if (route.surface === "settings") return <SettingsWorkspace key={companyKey} />;
  return <BriefingWorkspace key={companyKey} />;
}

export function App() {
  return (
    <SovereignNodeProvider>
      <SovereignShell>
        <ActiveSurface />
      </SovereignShell>
    </SovereignNodeProvider>
  );
}
