/**
 * JsonEditor — the attributes editor for the reference-data form
 * (design › UI: "typed key-value JSON; value shapes preserved, never
 * schema-checked per type"). The editor holds the raw JSON text and preserves
 * it byte-for-byte on round-trips; the ONLY client-side check is JSON syntax
 * (a syntax error blocks submit with an inline message) — value shapes are
 * never validated against any per-type schema (the pinned HLD answer).
 *
 * No dangerouslySetInnerHTML anywhere; the value is a plain textarea.
 */
import { useId, type ReactNode } from 'react';

export interface JsonEditorProps {
  /** Current JSON text (empty string = "no attributes"). */
  value: string;
  onChange: (next: string) => void;
  /** Stable test hook (rendered on the textarea). */
  testId?: string;
  label?: string;
  /** Optional hint under the editor. */
  hint?: ReactNode;
  disabled?: boolean;
}

export function JsonEditor({ value, onChange, testId = 'json-editor', label = 'Attributes (JSON)', hint, disabled = false }: JsonEditorProps) {
  const id = useId();
  return (
    <div className="flex flex-col gap-1">
      <label htmlFor={id} className="text-sm font-medium text-foreground">
        {label}
      </label>
      <textarea
        id={id}
        data-testid={testId}
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
        rows={5}
        spellCheck={false}
        placeholder='{"country": "US", "tier": 2}'
        className="w-full rounded-md border border-border bg-background px-2 py-1.5 font-mono text-sm text-foreground disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
      />
      {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
    </div>
  );
}

/** Parse the editor text; returns the parsed object or an error message.
 *  Empty/whitespace text means "no attributes" (undefined). */
export function parseAttributesJson(text: string): { ok: true; value?: Record<string, unknown> } | { ok: false; error: string } {
  const trimmed = text.trim();
  if (trimmed.length === 0) return { ok: true, value: undefined };
  try {
    const parsed: unknown = JSON.parse(trimmed);
    if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { ok: false, error: 'Attributes must be a JSON object of key-value pairs.' };
    }
    return { ok: true, value: parsed as Record<string, unknown> };
  } catch {
    return { ok: false, error: 'Attributes are not valid JSON — check the syntax (this is a syntax check only; values are never schema-checked).' };
  }
}
