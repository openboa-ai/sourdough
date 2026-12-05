import { useEffect, useState } from "react";
import type { SystemSectionId } from "../api/types";
import { useCompany } from "../state/companyStore";
import { SystemAppsOutboxTab } from "./system/SystemAppsOutboxTab";
import { SystemAuditTab } from "./system/SystemAuditTab";
import { SystemBackupTab } from "./system/SystemBackupTab";
import { SystemPoliciesRecoveryTab } from "./system/SystemPoliciesRecoveryTab";
import { SystemSettingsTab } from "./system/SystemSettingsTab";

export function SystemWorkspace({ initialSection = "settings" }: { initialSection?: SystemSectionId }) {
  const { data } = useCompany();
  const [section, setSection] = useState<SystemSectionId>(initialSection);

  useEffect(() => {
    setSection(initialSection);
  }, [initialSection]);

  const unknownOutboxCount = data.outbox.filter((o) => o.state === "outcome_unknown").length;
  const deadLetterCount = data.inboxItems.filter((i) => i.state === "dead_letter").length;

  const navItems: Array<{ id: SystemSectionId; label: string; count?: number }> = [
    { id: "settings", label: "General & Runtime" },
    { id: "apps", label: "Apps & Outbox", count: unknownOutboxCount || undefined },
    { id: "policies", label: "Policies & Recovery", count: deadLetterCount || undefined },
    { id: "audit", label: "Audit Log" },
    { id: "backup", label: "Backup & Export" },
  ];

  return (
    <div className="sd-system-layout">
      <nav className="sd-system-nav" aria-label="System settings sections">
        {navItems.map((item) => (
          <button
            key={item.id}
            type="button"
            className="sd-system-nav-item"
            data-active={section === item.id ? "true" : "false"}
            onClick={() => setSection(item.id)}
          >
            <span>{item.label}</span>
            {item.count !== undefined && (
              <span className="sd-utab-count sd-tabular">{item.count}</span>
            )}
          </button>
        ))}
      </nav>

      <section className="sd-system-content" aria-label="System settings content">
        {section === "settings" && <SystemSettingsTab />}
        {section === "apps" && <SystemAppsOutboxTab />}
        {section === "policies" && <SystemPoliciesRecoveryTab />}
        {section === "audit" && <SystemAuditTab />}
        {section === "backup" && <SystemBackupTab />}
      </section>
    </div>
  );
}
