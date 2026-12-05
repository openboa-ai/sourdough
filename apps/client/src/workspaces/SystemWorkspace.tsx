import { useState } from "react";
import { Tabs } from "@openboa/yogurt";
import { SystemAppsOutboxTab } from "./system/SystemAppsOutboxTab";
import { SystemAuditTab } from "./system/SystemAuditTab";
import { SystemBackupTab } from "./system/SystemBackupTab";
import { SystemPoliciesRecoveryTab } from "./system/SystemPoliciesRecoveryTab";
import { SystemSettingsTab } from "./system/SystemSettingsTab";

export function SystemWorkspace() {
  const [tab, setTab] = useState("settings");

  return (
    <div className="sd-stage-inner">
      <Tabs
        label="System settings sections"
        presentation="underline"
        value={tab}
        onValueChange={setTab}
        items={[
          { id: "settings", label: "Settings", panel: <SystemSettingsTab /> },
          { id: "apps", label: "Apps & Outbox", panel: <SystemAppsOutboxTab /> },
          { id: "policies", label: "Policies & Recovery", panel: <SystemPoliciesRecoveryTab /> },
          { id: "audit", label: "Audit Log", panel: <SystemAuditTab /> },
          { id: "backup", label: "Backup", panel: <SystemBackupTab /> },
        ]}
      />
    </div>
  );
}
