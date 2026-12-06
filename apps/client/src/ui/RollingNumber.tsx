export interface RollingNumberProps {
  value: string;
  splitDecimals?: boolean;
  className?: string;
}

/**
 * Tabular precision numeral with smooth key-based tick settle when the value updates.
 * Optionally mutes fractional currency cents (e.g. "$267,080" + ".00") for institutional readability.
 */
export function RollingNumber({
  value,
  splitDecimals = false,
  className = "",
}: RollingNumberProps) {
  if (splitDecimals) {
    const match = value.match(/^(.*?)(\.\d+)(\s*[A-Za-z%]*)$/);
    if (match) {
      const [, whole, frac, suffix] = match;
      return (
        <span key={value} className={`sd-roll-num sd-tabular ${className}`.trim()}>
          <span>{whole}</span>
          <span className="sd-currency-frac">{frac}</span>
          {suffix ? <span>{suffix}</span> : null}
        </span>
      );
    }
  }
  return (
    <span key={value} className={`sd-roll-num sd-tabular ${className}`.trim()}>
      {value}
    </span>
  );
}
