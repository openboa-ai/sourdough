import { Badge, Button, ButtonGroup } from "@openboa/yogurt";
import type { SystemSectionId } from "../api/types";
import { useCompany } from "../state/companyStore";
import { SystemAuditTab } from "./system/SystemAuditTab";
import { SystemBackupTab } from "./system/SystemBackupTab";
import { SystemPoliciesRecoveryTab } from "./system/SystemPoliciesRecoveryTab";
import { SystemSettingsTab } from "./system/SystemSettingsTab";

/**
 * Compact utility System surface (4 tabs; connectors & outbox live in promoted Apps workspace).
 */
export function SystemWorkspace({
  initialSection = "settings",
}: {
  initialSection?: SystemSectionId;
}) {
  const { data, activeRoute, replaceRoute } = useCompany();
  const section: SystemSectionId =
    activeRoute.kind === "system" ? (activeRoute.section ?? initialSection) : initialSection;

  const deadLetterCount = data.inboxItems.filter((i) => i.state === "dead_letter").length;

  const sections: Array<{ id: SystemSectionId; label: string; count?: number }> = [
    { id: "settings", label: "General & Runtime" },
    deadLetterCount > 0
      ? { id: "policies", label: "Policies & Recovery", count: deadLetterCount }
      : { id: "policies", label: "Policies & Recovery" },
    { id: "audit", label: "Audit Log" },
    { id: "backup", label: "Backup & Export" },
  ];

  const handleSelectSection = (next: SystemSectionId) => {
    replaceRoute({ kind: "system", section: next });
  };

  return (
    <div className="sd-system-shell">
      <div className="sd-system-inner">
        <header className="sd-system-header">
          <div>
            <h1 className="sd-page-headline">System</h1>
            <span className="sd-coord-cap">
              {data.status?.instance_id ? `${data.status.instance_id.toUpperCase()} · ` : ""}
              CONFIGURATION &amp; GOVERNANCE
            </span>
          </div>

          <nav aria-label="System settings sections">
            <ButtonGroup label="System settings sections">
              {sections.map((opt) => (
                <Button
                  key={opt.id}
                  type="button"
                  size="compact"
                  emphasis={section === opt.id ? "soft" : "quiet"}
                  aria-pressed={section === opt.id}
                  onClick={() => handleSelectSection(opt.id)}
                >
                  <span>{opt.label}</span>
                  {opt.count !== undefined && (
                    <Badge tone="warning" dot={false}>
                      {opt.count}
                    </Badge>
                  )}
                </Button>
              ))}
            </ButtonGroup>
          </nav>
        </header>

        <section className="sd-system-content" aria-label="System settings content">
          {section === "settings" && <SystemSettingsTab />}
          {section === "policies" && <SystemPoliciesRecoveryTab />}
          {section === "audit" && <SystemAuditTab />}
          {section === "backup" && <SystemBackupTab />}
        </section>
      </div>
    </div>
  );
}
