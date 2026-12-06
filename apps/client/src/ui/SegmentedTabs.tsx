export interface TabOption<T extends string> {
  value: T;
  label: string;
  count?: number;
}

export interface SegmentedTabsProps<T extends string> {
  label: string;
  value: T;
  onChange: (next: T) => void;
  options: ReadonlyArray<TabOption<T>>;
  size?: "compact" | "default";
  roleMode?: "tab" | "button";
  className?: string;
}

export function SegmentedTabs<T extends string>({
  label,
  value,
  onChange,
  options,
  size = "default",
  roleMode = "tab",
  className = "",
}: SegmentedTabsProps<T>) {
  const isTabMode = roleMode === "tab";
  return (
    <div
      className={`sd-utabs ${className}`.trim()}
      data-size={size}
      role={isTabMode ? "tablist" : "group"}
      aria-label={label}
    >
      {options.map((opt) => {
        const active = opt.value === value;
        return (
          <button
            key={opt.value}
            type="button"
            role={isTabMode ? "tab" : undefined}
            aria-selected={isTabMode ? active : undefined}
            aria-pressed={!isTabMode ? active : undefined}
            className="sd-utab"
            data-active={active ? "true" : "false"}
            onClick={() => onChange(opt.value)}
          >
            <span className="sd-utab-label">{opt.label}</span>
            {opt.count !== undefined && (
              <span className="sd-utab-count sd-tabular">{opt.count}</span>
            )}
          </button>
        );
      })}
    </div>
  );
}
