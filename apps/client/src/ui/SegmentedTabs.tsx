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
  className?: string;
}

export function SegmentedTabs<T extends string>({
  label,
  value,
  onChange,
  options,
  size = "default",
  className = "",
}: SegmentedTabsProps<T>) {
  return (
    <div
      className={`sd-utabs ${className}`.trim()}
      data-size={size}
      role="tablist"
      aria-label={label}
    >
      {options.map((opt) => {
        const active = opt.value === value;
        return (
          <button
            key={opt.value}
            type="button"
            role="tab"
            aria-selected={active}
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
