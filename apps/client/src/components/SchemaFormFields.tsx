import {
  Badge,
  DisclosureRow,
  Select,
  Switch,
  Textarea,
  TextField,
  TokenInput,
} from "@openboa/yogurt";
import type { ReactNode } from "react";
import type { JsonObject } from "../api/types";
import { humanConfigHeading } from "../state/format";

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
  anyOf?: SchemaProperty[];
}

interface SchemaFormFieldsProps {
  schema: JsonObject;
  values: JsonObject;
  onChange: (next: JsonObject) => void;
  onReplacePath?: ((dotPath: string) => void) | undefined;
  envOverrides?: Record<string, string> | undefined;
  rootDefs?: Record<string, SchemaProperty> | undefined;
  pathPrefix?: string;
  depth?: number;
  embedded?: boolean;
}

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readStringArray(value: unknown): string[] | undefined {
  if (!Array.isArray(value)) return undefined;
  return value.filter((item): item is string => typeof item === "string");
}

function parseSchemaMap(raw: unknown): Record<string, SchemaProperty> | undefined {
  if (!isJsonObject(raw)) return undefined;
  const out: Record<string, SchemaProperty> = {};
  for (const [key, entry] of Object.entries(raw)) {
    const parsed = parseSchemaProperty(entry);
    if (parsed) out[key] = parsed;
  }
  return out;
}

function parseSchemaProperty(raw: unknown): SchemaProperty | null {
  if (!isJsonObject(raw)) return null;
  const prop: SchemaProperty = {};
  if (typeof raw.$ref === "string") prop.$ref = raw.$ref;
  if (typeof raw.type === "string") prop.type = raw.type;
  if (typeof raw.title === "string") prop.title = raw.title;
  if (typeof raw.description === "string") prop.description = raw.description;
  const enumVals = readStringArray(raw.enum);
  if (enumVals) prop.enum = enumVals;
  if ("default" in raw) prop.default = raw.default;
  const items = parseSchemaProperty(raw.items);
  if (items) prop.items = items;
  const properties = parseSchemaMap(raw.properties);
  if (properties) prop.properties = properties;
  const required = readStringArray(raw.required);
  if (required) prop.required = required;
  if ("additionalProperties" in raw) prop.additionalProperties = raw.additionalProperties;
  if (Array.isArray(raw.anyOf)) {
    prop.anyOf = raw.anyOf
      .map((entry) => parseSchemaProperty(entry))
      .filter((entry): entry is SchemaProperty => entry !== null);
  }
  return prop;
}

function mergeSchemaMeta(
  base: SchemaProperty,
  override: SchemaProperty,
  includeDefault: boolean,
): SchemaProperty {
  const title = override.title ?? base.title;
  const description = override.description ?? base.description;
  const defaultVal = includeDefault ? (override.default ?? base.default) : base.default;
  return {
    ...base,
    ...(title !== undefined ? { title } : {}),
    ...(description !== undefined ? { description } : {}),
    ...(defaultVal !== undefined ? { default: defaultVal } : {}),
  };
}

function resolveRef(prop: SchemaProperty, defs: Record<string, SchemaProperty>): SchemaProperty {
  if (prop.$ref?.startsWith("#/$defs/")) {
    const defName = prop.$ref.slice("#/$defs/".length);
    const target = defs[defName];
    if (target) {
      return mergeSchemaMeta(target, prop, false);
    }
  }
  if (Array.isArray(prop.anyOf)) {
    const nonNull = prop.anyOf.find((x) => x.type !== "null");
    if (nonNull) {
      const resolved = resolveRef(nonNull, defs);
      return mergeSchemaMeta(resolved, prop, true);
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

function SchemaFieldRow({
  title,
  description,
  lockedByEnv,
  control,
  stacked = false,
}: {
  title: string;
  description: string | undefined;
  lockedByEnv: boolean;
  control: ReactNode;
  stacked?: boolean;
}) {
  return (
    <div className="sd-settings-row" data-stacked={stacked ? "true" : "false"}>
      <div className="sd-settings-meta">
        <div className="sd-settings-title-line">
          <span className="sd-settings-label">{title}</span>
          {lockedByEnv && (
            <Badge tone="neutral" dot={false}>
              Locked by env
            </Badge>
          )}
        </div>
        {description && <p className="sd-settings-desc">{description}</p>}
      </div>
      <div className="sd-settings-control">{control}</div>
    </div>
  );
}

function SchemaJsonDisclosureRow({
  title,
  current,
  disabled,
  onUpdate,
}: {
  title: string;
  current: unknown;
  disabled: boolean;
  onUpdate: (val: unknown) => void;
}) {
  const textVal =
    typeof current === "string"
      ? current
      : current === undefined || current === null
        ? ""
        : JSON.stringify(current, null, 2);

  return (
    <div className="sd-settings-disclosure-row">
      <DisclosureRow label={`${title} (Advanced JSON)`} initiallyOpen={false}>
        <div className="sd-pt-8">
          <Textarea
            label={`${title} (JSON)`}
            hiddenLabel
            disabled={disabled}
            rows={4}
            value={textVal}
            onChange={(e) => {
              const raw = e.target.value;
              if (!raw.trim()) {
                onUpdate(undefined);
                return;
              }
              try {
                onUpdate(JSON.parse(raw));
              } catch {
                onUpdate(raw);
              }
            }}
          />
        </div>
      </DisclosureRow>
    </div>
  );
}

function SchemaScalarControl({
  title,
  kind,
  prop,
  defs,
  current,
  disabled,
  onUpdate,
}: {
  title: string;
  kind: string;
  prop: SchemaProperty;
  defs: Record<string, SchemaProperty>;
  current: unknown;
  disabled: boolean;
  onUpdate: (val: unknown, markReplace?: boolean) => void;
}) {
  if (Array.isArray(prop.enum) && prop.enum.length > 0) {
    return (
      <Select
        label={title}
        hiddenLabel
        size="compact"
        disabled={disabled}
        value={String(current ?? prop.enum[0])}
        options={prop.enum.map((opt) => ({ id: opt, label: opt }))}
        onValueChange={(next) => onUpdate(next)}
      />
    );
  }

  if (kind === "boolean") {
    return (
      <Switch
        label=""
        aria-label={title}
        disabled={disabled}
        checked={Boolean(current)}
        onCheckedChange={(checked) => onUpdate(checked)}
      />
    );
  }

  if (kind === "integer" || kind === "number") {
    return (
      <TextField
        label={title}
        hiddenLabel
        size="compact"
        type="number"
        disabled={disabled}
        value={current === undefined || current === null ? "" : String(current)}
        onChange={(e) => {
          const n = Number(e.target.value);
          onUpdate(e.target.value === "" ? undefined : Number.isFinite(n) ? n : undefined);
        }}
      />
    );
  }

  if (kind === "array" && isStringArrayProp(prop, defs)) {
    const listVal = Array.isArray(current) ? current.map((x) => String(x)) : [];
    return (
      <TokenInput
        label={title}
        hiddenLabel
        values={listVal}
        disabled={disabled}
        placeholder={`Add ${title.toLowerCase()} entry…`}
        onValuesChange={(nextList) => onUpdate(nextList, true)}
      />
    );
  }

  return (
    <TextField
      label={title}
      hiddenLabel
      size="compact"
      type="text"
      disabled={disabled}
      value={current === undefined || current === null ? "" : String(current)}
      onChange={(e) => onUpdate(e.target.value)}
    />
  );
}

function SchemaScalarRow({
  fieldKey,
  prop,
  defs,
  current,
  disabled,
  isRequired,
  onUpdate,
}: {
  fieldKey: string;
  prop: SchemaProperty;
  defs: Record<string, SchemaProperty>;
  current: unknown;
  disabled: boolean;
  isRequired: boolean;
  onUpdate: (val: unknown, markReplace?: boolean) => void;
}) {
  const title = `${humanConfigHeading(prop.title ?? fieldKey)}${isRequired ? " *" : ""}`;
  const kind = resolveType(prop);
  const isStringArray = kind === "array" && isStringArrayProp(prop, defs);

  if (
    (kind === "object" || kind === "array") &&
    !isStringArray &&
    !(prop.enum && prop.enum.length > 0)
  ) {
    return (
      <SchemaJsonDisclosureRow
        title={title}
        current={current}
        disabled={disabled}
        onUpdate={(val) => onUpdate(val, true)}
      />
    );
  }

  return (
    <SchemaFieldRow
      title={title}
      description={prop.description}
      lockedByEnv={disabled}
      stacked={isStringArray}
      control={
        <SchemaScalarControl
          title={title}
          kind={kind}
          prop={prop}
          defs={defs}
          current={current}
          disabled={disabled}
          onUpdate={onUpdate}
        />
      }
    />
  );
}

function SchemaObjectFields({
  properties,
  requiredKeys,
  defs,
  values,
  onChange,
  onReplacePath,
  envOverrides,
  pathPrefix,
  depth,
  embedded,
}: {
  properties: Record<string, SchemaProperty>;
  requiredKeys: readonly string[];
  defs: Record<string, SchemaProperty>;
  values: JsonObject;
  onChange: (next: JsonObject) => void;
  onReplacePath: ((dotPath: string) => void) | undefined;
  envOverrides: Record<string, string> | undefined;
  pathPrefix: string;
  depth: number;
  embedded: boolean;
}) {
  const required = new Set<string>(requiredKeys);

  const updateKey = (key: string, val: unknown, markReplace = false) => {
    const next: JsonObject = { ...values };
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

  const renderScalarList = () =>
    scalarEntries.map(([key, prop]) => {
      const dotPath = pathPrefix ? `${pathPrefix}.${key}` : key;
      return (
        <SchemaScalarRow
          key={key}
          fieldKey={key}
          prop={prop}
          defs={defs}
          current={values[key] ?? prop.default}
          disabled={Boolean(envOverrides?.[dotPath])}
          isRequired={required.has(key)}
          onUpdate={(val, markReplace) => updateKey(key, val, markReplace)}
        />
      );
    });

  return (
    <div className={embedded ? "sd-stack-16 sd-gap-0" : "sd-stack-16"}>
      {scalarEntries.length > 0 &&
        (embedded ? (
          <div>{renderScalarList()}</div>
        ) : (
          <div className="sd-settings-section">{renderScalarList()}</div>
        ))}

      {objectEntries.map(([key, prop]) => {
        if (!prop.properties) return null;
        const dotPath = pathPrefix ? `${pathPrefix}.${key}` : key;
        const current = values[key] ?? prop.default;
        const nestedVal: JsonObject = isJsonObject(current) ? current : {};
        const sectionTitle = humanConfigHeading(prop.title ?? key);
        const defaultExpanded = depth === 0 && (key === "company" || key === "repo");

        if (defaultExpanded) {
          return (
            <section key={key} className="sd-settings-section">
              <header className="sd-settings-section-head">{sectionTitle}</header>
              <SchemaObjectFields
                properties={prop.properties}
                requiredKeys={prop.required ?? []}
                defs={defs}
                values={nestedVal}
                onChange={(nextNested) => updateKey(key, nextNested)}
                onReplacePath={onReplacePath}
                envOverrides={envOverrides}
                pathPrefix={dotPath}
                depth={depth + 1}
                embedded
              />
            </section>
          );
        }

        return (
          <DisclosureRow key={key} label={sectionTitle} initiallyOpen={false}>
            <div className="sd-pt-10">
              <SchemaObjectFields
                properties={prop.properties}
                requiredKeys={prop.required ?? []}
                defs={defs}
                values={nestedVal}
                onChange={(nextNested) => updateKey(key, nextNested)}
                onReplacePath={onReplacePath}
                envOverrides={envOverrides}
                pathPrefix={dotPath}
                depth={depth + 1}
                embedded={false}
              />
            </div>
          </DisclosureRow>
        );
      })}
    </div>
  );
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
  const defs = rootDefs ?? parseSchemaMap(schema.$defs) ?? {};
  const properties = parseSchemaMap(schema.properties);
  if (!properties) {
    return <span className="sd-muted-small">No configurable fields declared for this schema.</span>;
  }
  const requiredKeys = readStringArray(schema.required) ?? [];

  return (
    <SchemaObjectFields
      properties={properties}
      requiredKeys={requiredKeys}
      defs={defs}
      values={values}
      onChange={onChange}
      onReplacePath={onReplacePath}
      envOverrides={envOverrides}
      pathPrefix={pathPrefix}
      depth={depth}
      embedded={embedded}
    />
  );
}
