import { useEffect, useState } from "react";
import type { SystemSectionId } from "../api/types";
import { useCompany } from "../state/companyStore";
import { SegmentedTabs } from "../ui/SegmentedTabs";
import { SystemAppsOutboxTab } from "./system/SystemAppsOutboxTab";
import { SystemAuditTab } from "./system/SystemAuditTab";
import { SystemBackupTab } from "./system/SystemBackupTab";
import { SystemPoliciesRecoveryTab } from "./system/SystemPoliciesRecoveryTab";
import { SystemSettingsTab } from "./system/SystemSettingsTab";

/**
 * Single-column borderless System gallery with top soft-square section switcher
 * (eliminating the redundant inner 210px sub-rail).
 */
export function SystemWorkspace({ initialSection = "settings" }: { initialSection?: SystemSectionId }) {
  const { data } = useCompany();
  const [section, setSection] = useState<SystemSectionId>(initialSection);

  useEffect(() => {
    setSection(initialSection);
  }, [initialSection]);

  const unknownOutboxCount = data.outbox.filter((o) => o.state === "outcome_unknown").length;
  const deadLetterCount = data.inboxItems.filter((i) => i.state === "dead_letter").length;

  return (
    <div className="sd-system-shell">
      <div className="sd-system-inner">
        <header className="sd-system-header">
          <div>
            <h1 className="sd-page-headline">System</h1>
            <span className="sd-coord-cap">
              {data.status?.instance_id ? `${data.status.instance_id.toUpperCase()} · ` : ""}CONFIGURATION &amp; GOVERNANCE
            </span>
          </div>

          <SegmentedTabs
            label="System settings sections"
            roleMode="button"
            value={section}
            onChange={setSection}
            options={[
              { value: "settings", label: "General & Runtime" },
              { value: "apps", label: "Apps & Outbox", count: unknownOutboxCount || undefined },
              { value: "policies", label: "Policies & Recovery", count: deadLetterCount || undefined },
              { value: "audit", label: "Audit Log" },
              { value: "backup", label: "Backup & Export" },
            ]}
          />
        </header>

        <section className="sd-system-content" aria-label="System settings content">
          {section === "settings" && <SystemSettingsTab />}
          {section === "apps" && <SystemAppsOutboxTab />}
          {section === "policies" && <SystemPoliciesRecoveryTab />}
          {section === "audit" && <SystemAuditTab />}
          {section === "backup" && <SystemBackupTab />}
        </section>
      </div>
    </div>
  );
}
