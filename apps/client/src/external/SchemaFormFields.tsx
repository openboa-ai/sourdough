import { DisclosureRow } from "@openboa/yogurt/disclosure-row";
import { Switch } from "@openboa/yogurt/switch";
import { humanConfigHeading } from "../state/format";
import { SettingsRow } from "../ui/SettingsRow";
import { StringListInput } from "../ui/StringListInput";

interface SchemaProperty {
  $ref?: string;
  type?: string;
  title?: string;
  description?: string;
  enum?: string[];
  default?: unknown;
  items?: SchemaProperty;
  properties?: Record<string, SchemaProperty>;
  required?: string[];
  additionalProperties?: unknown;
  anyOf?: Array<SchemaProperty>;
}

interface SchemaFormFieldsProps {
  schema: Record<string, unknown>;
  values: Record<string, unknown>;
  onChange: (next: Record<string, unknown>) => void;
  onReplacePath?: (dotPath: string) => void;
  envOverrides?: Record<string, string>;
  rootDefs?: Record<string, SchemaProperty>;
  pathPrefix?: string;
  depth?: number;
  embedded?: boolean;
}

function resolveRef(
  prop: SchemaProperty,
  defs: Record<string, SchemaProperty>,
): SchemaProperty {
  if (prop.$ref && prop.$ref.startsWith("#/$defs/")) {
    const defName = prop.$ref.slice("#/$defs/".length);
    const target = defs[defName];
    if (target) {
      return {
        ...target,
        title: prop.title ?? target.title,
        description: prop.description ?? target.description,
      };
    }
  }
  if (Array.isArray(prop.anyOf)) {
    const nonNull = prop.anyOf.find((x) => x.type !== "null");
    if (nonNull) {
      const resolved = resolveRef(nonNull, defs);
      return {
        ...resolved,
        title: prop.title ?? resolved.title,
        description: prop.description ?? resolved.description,
        default: prop.default ?? resolved.default,
      };
    }
  }
  return prop;
}

function resolveType(prop: SchemaProperty): string {
  if (prop.type) return prop.type;
  if (prop.properties) return "object";
  return "string";
}

function isStringArrayProp(prop: SchemaProperty, defs: Record<string, SchemaProperty>): boolean {
  if (prop.type !== "array") return false;
  if (!prop.items) return true;
  const itemProp = resolveRef(prop.items, defs);
  return !itemProp.type || itemProp.type === "string";
}

export function SchemaFormFields({
  schema,
  values,
  onChange,
  onReplacePath,
  envOverrides,
  rootDefs,
  pathPrefix = "",
  depth = 0,
  embedded = false,
}: SchemaFormFieldsProps) {
  const defs =
    rootDefs ??
    ((schema.$defs && typeof schema.$defs === "object"
      ? schema.$defs
      : {}) as Record<string, SchemaProperty>);

  const rawProps = schema.properties;
  if (!rawProps || typeof rawProps !== "object") {
    return (
      <span className="sd-muted-small">No configurable fields declared for this schema.</span>
    );
  }
  const properties = rawProps as Record<string, SchemaProperty>;
  const required = new Set<string>(Array.isArray(schema.required) ? schema.required : []);

  const updateKey = (key: string, val: unknown, markReplace = false) => {
    const next = { ...values };
    if (val === undefined || val === "") {
      delete next[key];
    } else {
      next[key] = val;
    }
    if (markReplace && onReplacePath) {
      const fullPath = pathPrefix ? `${pathPrefix}.${key}` : key;
      onReplacePath(fullPath);
    }
    onChange(next);
  };

  const scalarEntries: Array<[string, SchemaProperty]> = [];
  const objectEntries: Array<[string, SchemaProperty]> = [];

  for (const [key, rawProp] of Object.entries(properties)) {
    const prop = resolveRef(rawProp, defs);
    const kind = resolveType(prop);
    if (kind === "object" && prop.properties && depth < 2) {
      objectEntries.push([key, prop]);
    } else {
      scalarEntries.push([key, prop]);
    }
  }

  const renderScalarRow = (key: string, prop: SchemaProperty) => {
    const dotPath = pathPrefix ? `${pathPrefix}.${key}` : key;
    const envLockedBy = envOverrides?.[dotPath];
    const title = `${humanConfigHeading(prop.title ?? key)}${required.has(key) ? " *" : ""}`;
    const kind = resolveType(prop);
    const current = values[key] ?? prop.default;
    const disabled = Boolean(envLockedBy);

    if (Array.isArray(prop.enum) && prop.enum.length > 0) {
      return (
        <SettingsRow
          key={key}
          title={title}
          description={prop.description}
          lockedByEnv={disabled}
          control={
            <select
              aria-label={title}
              className="sd-native-select"
              disabled={disabled}
              value={String(current ?? prop.enum[0])}
              onChange={(e) => updateKey(key, e.target.value)}
            >
              {prop.enum.map((opt) => (
                <option key={opt} value={opt}>
                  {opt}
                </option>
              ))}
            </select>
          }
        />
      );
    }

    if (kind === "boolean") {
      return (
        <SettingsRow
          key={key}
          title={title}
          description={prop.description}
          lockedByEnv={disabled}
          control={
            <Switch
              label=""
              aria-label={title}
              disabled={disabled}
              checked={Boolean(current)}
              onCheckedChange={(checked) => updateKey(key, checked)}
            />
          }
        />
      );
    }

    if (kind === "integer" || kind === "number") {
      return (
        <SettingsRow
          key={key}
          title={title}
          description={prop.description}
          lockedByEnv={disabled}
          control={
            <input
              type="number"
              aria-label={title}
              className="sd-native-input sd-tabular"
              style={{ maxInlineSize: 112, textAlign: "end" }}
              disabled={disabled}
              value={current === undefined || current === null ? "" : String(current)}
              onChange={(e) => {
                const n = Number(e.target.value);
                updateKey(
                  key,
                  e.target.value === "" ? undefined : Number.isFinite(n) ? n : undefined,
                );
              }}
            />
          }
        />
      );
    }

    if (kind === "array" && isStringArrayProp(prop, defs)) {
      const listVal = Array.isArray(current) ? current.map((x) => String(x)) : [];
      return (
        <SettingsRow
          key={key}
          title={title}
          description={prop.description}
          lockedByEnv={disabled}
          stacked
          control={
            <StringListInput
              label={title}
              values={listVal}
              disabled={disabled}
              placeholder={`Add ${title.toLowerCase()} entry…`}
              onChange={(nextList) => updateKey(key, nextList, true)}
            />
          }
        />
      );
    }

    if (kind === "object" || kind === "array") {
      const textVal =
        typeof current === "string"
          ? current
          : current === undefined || current === null
            ? ""
            : JSON.stringify(current, null, 2);
      return (
        <div key={key} style={{ padding: "10px 18px", borderBlockEnd: "1px solid var(--yg-border-subtle)" }}>
          <DisclosureRow label={`${title} (Advanced JSON)`} initiallyOpen={false}>
            <div style={{ paddingBlockStart: 8 }}>
              <textarea
                aria-label={`${title} (JSON)`}
                className="sd-native-textarea sd-mono"
                disabled={disabled}
                rows={4}
                value={textVal}
                onChange={(e) => {
                  const raw = e.target.value;
                  if (!raw.trim()) {
                    updateKey(key, undefined, true);
                    return;
                  }
                  try {
                    updateKey(key, JSON.parse(raw), true);
                  } catch {
                    updateKey(key, raw, true);
                  }
                }}
              />
            </div>
          </DisclosureRow>
        </div>
      );
    }

    return (
      <SettingsRow
        key={key}
        title={title}
        description={prop.description}
        lockedByEnv={disabled}
        control={
          <input
            type="text"
            aria-label={title}
            className="sd-native-input"
            disabled={disabled}
            value={current === undefined || current === null ? "" : String(current)}
            onChange={(e) => updateKey(key, e.target.value)}
          />
        }
      />
    );
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: embedded ? 0 : 16 }}>
      {scalarEntries.length > 0 &&
        (embedded ? (
          <div>{scalarEntries.map(([key, prop]) => renderScalarRow(key, prop))}</div>
        ) : (
          <div className="sd-settings-section">
            {scalarEntries.map(([key, prop]) => renderScalarRow(key, prop))}
          </div>
        ))}

      {objectEntries.map(([key, prop]) => {
        const dotPath = pathPrefix ? `${pathPrefix}.${key}` : key;
        const current = values[key] ?? prop.default;
        const nestedVal =
          current && typeof current === "object" && !Array.isArray(current)
            ? (current as Record<string, unknown>)
            : {};
        const sectionTitle = humanConfigHeading(prop.title ?? key);
        const defaultExpanded = depth === 0 && (key === "company" || key === "repo");

        if (defaultExpanded) {
          return (
            <section key={key} className="sd-settings-section">
              <header className="sd-settings-section-head">{sectionTitle}</header>
              <SchemaFormFields
                schema={prop as unknown as Record<string, unknown>}
                values={nestedVal}
                onChange={(nextNested) => updateKey(key, nextNested)}
                onReplacePath={onReplacePath}
                envOverrides={envOverrides}
                rootDefs={defs}
                pathPrefix={dotPath}
                depth={depth + 1}
                embedded
              />
            </section>
          );
        }

        return (
          <DisclosureRow key={key} label={sectionTitle} initiallyOpen={false}>
            <div style={{ paddingBlockStart: 10 }}>
              <SchemaFormFields
                schema={prop as unknown as Record<string, unknown>}
                values={nestedVal}
                onChange={(nextNested) => updateKey(key, nextNested)}
                onReplacePath={onReplacePath}
                envOverrides={envOverrides}
                rootDefs={defs}
                pathPrefix={dotPath}
                depth={depth + 1}
              />
            </div>
          </DisclosureRow>
        );
      })}
    </div>
  );
}
