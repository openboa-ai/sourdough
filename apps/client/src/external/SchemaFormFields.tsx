import { Select } from "@openboa/yogurt/select";
import { Stack } from "@openboa/yogurt/stack";
import { Switch } from "@openboa/yogurt/switch";
import { Text } from "@openboa/yogurt/text";
import { TextField } from "@openboa/yogurt/text-field";
import { Textarea } from "@openboa/yogurt/textarea";

interface SchemaProperty {
  type?: string;
  title?: string;
  description?: string;
  enum?: string[];
  default?: unknown;
  anyOf?: Array<{ type?: string }>;
}

interface SchemaFormFieldsProps {
  schema: Record<string, unknown>;
  values: Record<string, unknown>;
  onChange: (next: Record<string, unknown>) => void;
}

function resolveType(prop: SchemaProperty): string {
  if (prop.type) return prop.type;
  if (Array.isArray(prop.anyOf)) {
    const nonNull = prop.anyOf.find((x) => x.type && x.type !== "null");
    if (nonNull?.type) return nonNull.type;
  }
  return "string";
}

export function SchemaFormFields({ schema, values, onChange }: SchemaFormFieldsProps) {
  const rawProps = schema.properties;
  if (!rawProps || typeof rawProps !== "object") {
    return <Text variant="help">This adapter requires no additional configuration fields.</Text>;
  }
  const properties = rawProps as Record<string, SchemaProperty>;
  const required = new Set<string>(Array.isArray(schema.required) ? schema.required : []);

  const updateKey = (key: string, val: unknown) => {
    const next = { ...values };
    if (val === undefined || val === "") {
      delete next[key];
    } else {
      next[key] = val;
    }
    onChange(next);
  };

  return (
    <Stack gap={12}>
      {Object.entries(properties).map(([key, prop]) => {
        const label = `${prop.title ?? key}${required.has(key) ? " *" : ""}`;
        const kind = resolveType(prop);
        const current = values[key] ?? prop.default;

        if (Array.isArray(prop.enum) && prop.enum.length > 0) {
          return (
            <Select
              key={key}
              label={label}
              help={prop.description}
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
              value={current === undefined || current === null ? "" : String(current)}
              onChange={(e) => {
                const n = Number(e.target.value);
                updateKey(key, e.target.value === "" ? undefined : Number.isFinite(n) ? n : undefined);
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
              rows={3}
              value={textVal}
              onChange={(e) => {
                const raw = e.target.value;
                if (!raw.trim()) {
                  updateKey(key, undefined);
                  return;
                }
                try {
                  updateKey(key, JSON.parse(raw));
                } catch {
                  updateKey(key, raw);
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
            value={current === undefined || current === null ? "" : String(current)}
            onChange={(e) => updateKey(key, e.target.value)}
          />
        );
      })}
    </Stack>
  );
}
