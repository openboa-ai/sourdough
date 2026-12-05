import type { ReactNode } from "react";

export interface SettingsRowProps {
  title: string;
  description?: string;
  lockedByEnv?: boolean;
  stacked?: boolean;
  control: ReactNode;
}

export function SettingsRow({
  title,
  description,
  lockedByEnv = false,
  stacked = false,
  control,
}: SettingsRowProps) {
  return (
    <div className="sd-settings-row" data-stacked={stacked ? "true" : "false"}>
      <div className="sd-settings-meta">
        <div className="sd-settings-title-line">
          <span className="sd-settings-label">{title}</span>
          {lockedByEnv && <span className="sd-env-lock-tag">Locked by env</span>}
        </div>
        {description && <p className="sd-settings-desc">{description}</p>}
      </div>
      <div className="sd-settings-control">{control}</div>
    </div>
  );
}
