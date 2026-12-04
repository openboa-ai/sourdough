import { DisclosureRow } from "@openboa/yogurt/disclosure-row";
import { Select } from "@openboa/yogurt/select";
import { Stack } from "@openboa/yogurt/stack";
import { Switch } from "@openboa/yogurt/switch";
import { Text } from "@openboa/yogurt/text";
import { TextField } from "@openboa/yogurt/text-field";
import { Textarea } from "@openboa/yogurt/textarea";

interface SchemaProperty {
  $ref?: string;
  type?: string;
  title?: string;
  description?: string;
  enum?: string[];
  default?: unknown;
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
}

function resolveRef(
  prop: SchemaProperty,
  defs: Record<string, SchemaProperty>,
): SchemaProperty {
  if (prop.$ref && prop.$ref.startsWith("#/$defs/")) {
    const defName = prop.$ref.slice("#/$defs/".length);
    const target = defs[defName];
    if (target) {
      return { ...target, title: prop.title ?? target.title, description: prop.description ?? target.description };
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

export function SchemaFormFields({
  schema,
  values,
  onChange,
  onReplacePath,
  envOverrides,
  rootDefs,
  pathPrefix = "",
  depth = 0,
}: SchemaFormFieldsProps) {
  const defs =
    rootDefs ??
    ((schema.$defs && typeof schema.$defs === "object"
      ? schema.$defs
      : {}) as Record<string, SchemaProperty>);

  const rawProps = schema.properties;
  if (!rawProps || typeof rawProps !== "object") {
    return <Text variant="help">No configurable fields declared for this schema.</Text>;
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

  return (
    <Stack gap={12}>
      {Object.entries(properties).map(([key, rawProp]) => {
        const prop = resolveRef(rawProp, defs);
        const dotPath = pathPrefix ? `${pathPrefix}.${key}` : key;
        const envLockedBy = envOverrides?.[dotPath];
        const label = `${prop.title ?? key}${required.has(key) ? " *" : ""}${
          envLockedBy ? ` (locked by ${envLockedBy})` : ""
        }`;
        const kind = resolveType(prop);
        const current = values[key] ?? prop.default;

        if (kind === "object" && prop.properties && depth < 2) {
          const nestedVal =
            current && typeof current === "object" && !Array.isArray(current)
              ? (current as Record<string, unknown>)
              : {};
          return (
            <DisclosureRow
              key={key}
              label={prop.title ?? key.replace(/_/g, " ")}
              initiallyOpen={depth === 0 && (key === "company" || key === "repo")}
            >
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
            </DisclosureRow>
          );
        }

        if (Array.isArray(prop.enum) && prop.enum.length > 0) {
          return (
            <Select
              key={key}
              label={label}
              help={prop.description}
              disabled={Boolean(envLockedBy)}
              value={String(current ?? prop.enum[0])}
              options={prop.enum.map((opt) => ({ id: opt, label: opt }))}
              onValueChange={(v) => updateKey(key, v)}
            />
          );
        }

        if (kind === "boolean") {
          return (
            <Switch
              key={key}
              label={label}
              help={prop.description}
              disabled={Boolean(envLockedBy)}
              checked={Boolean(current)}
              onCheckedChange={(checked) => updateKey(key, checked)}
            />
          );
        }

        if (kind === "integer" || kind === "number") {
          return (
            <TextField
              key={key}
              label={label}
              help={prop.description}
              type="number"
              disabled={Boolean(envLockedBy)}
              value={current === undefined || current === null ? "" : String(current)}
              onChange={(e) => {
                const n = Number(e.target.value);
                updateKey(
                  key,
                  e.target.value === "" ? undefined : Number.isFinite(n) ? n : undefined,
                );
              }}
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
            <Textarea
              key={key}
              label={`${label} (JSON)`}
              help={prop.description}
              disabled={Boolean(envLockedBy)}
              rows={3}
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
          );
        }

        return (
          <TextField
            key={key}
            label={label}
            help={prop.description}
            disabled={Boolean(envLockedBy)}
            value={current === undefined || current === null ? "" : String(current)}
            onChange={(e) => updateKey(key, e.target.value)}
          />
        );
      })}
    </Stack>
  );
}
