import type { EmployeeStatusTone } from "../state/format";

export interface StatusDotProps {
  tone: EmployeeStatusTone;
  label?: string;
  size?: "sm" | "md";
  pulse?: boolean;
  className?: string;
}

export function StatusDot({
  tone,
  label,
  size = "sm",
  pulse = false,
  className = "",
}: StatusDotProps) {
  return (
    <span
      className={`sd-status-inline ${className}`.trim()}
      data-tone={tone}
      data-size={size}
    >
      <span
        className="sd-status-dot"
        data-tone={tone}
        data-pulse={pulse ? "true" : "false"}
        aria-hidden="true"
      />
      {label && <span className="sd-status-label">{label}</span>}
    </span>
  );
}
