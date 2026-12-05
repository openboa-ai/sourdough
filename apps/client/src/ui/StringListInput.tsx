import { useState } from "react";
import { Icon } from "@openboa/yogurt";

export interface StringListInputProps {
  label: string;
  values: string[];
  placeholder?: string;
  disabled?: boolean;
  onChange: (next: string[]) => void;
}

export function StringListInput({
  label,
  values,
  placeholder = "Add item and press Enter",
  disabled = false,
  onChange,
}: StringListInputProps) {
  const [draft, setDraft] = useState("");

  const addItem = () => {
    const trimmed = draft.trim();
    if (!trimmed) return;
    if (!values.includes(trimmed)) {
      onChange([...values, trimmed]);
    }
    setDraft("");
  };

  const removeItem = (idx: number) => {
    onChange(values.filter((_, i) => i !== idx));
  };

  return (
    <div className="sd-chip-input-box" data-disabled={disabled ? "true" : "false"}>
      {values.length > 0 && (
        <div className="sd-chip-list" role="list" aria-label={`${label} items`}>
          {values.map((item, idx) => (
            <span key={`${item}-${idx}`} className="sd-chip-item" role="listitem">
              <span className="sd-mono">{item}</span>
              {!disabled && (
                <button
                  type="button"
                  className="sd-chip-remove"
                  aria-label={`Remove ${item}`}
                  onClick={() => removeItem(idx)}
                >
                  <Icon name="close" />
                </button>
              )}
            </span>
          ))}
        </div>
      )}
      {!disabled && (
        <div className="sd-chip-add-row">
          <input
            type="text"
            className="sd-native-input"
            aria-label={label}
            value={draft}
            placeholder={placeholder}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                addItem();
              }
            }}
          />
          <button
            type="button"
            className="sd-mini-btn"
            disabled={!draft.trim()}
            onClick={addItem}
          >
            Add
          </button>
        </div>
      )}
      {values.length === 0 && disabled && (
        <span className="sd-muted-small">None configured</span>
      )}
    </div>
  );
}
