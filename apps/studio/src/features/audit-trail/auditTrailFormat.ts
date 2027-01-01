/**
 * Audit trail formatters and time-value conversion (design › UI › Rendering
 * conventions, › Audit trail screen; task 2.4). No date library is added:
 * timestamps render the platform's ISO value verbatim, absent values render
 * `—`, and changed fields render `${field}: ${old} → ${new}`.
 */
export const NO_VALUE = '—';

/** Render a changed-field value or scalar: null/undefined → `—`, else String. */
export function formatValue(value: string | number | boolean | null | undefined): string {
  if (value === null || value === undefined) return NO_VALUE;
  return String(value);
}

/** Render one changed field as `field: old → new`. */
export function formatChangedField(change: {
  readonly field: string;
  readonly oldValue?: string | number | boolean | null;
  readonly newValue?: string | number | boolean | null;
}): string {
  return `${change.field}: ${formatValue(change.oldValue)} → ${formatValue(change.newValue)}`;
}

/** Render a timestamp ISO string verbatim, or `—` when absent. */
export function formatTimestamp(iso: string | null | undefined): string {
  return iso ? iso : NO_VALUE;
}

/** Render a list as comma-separated text, or `—` when absent/empty. */
export function formatList(values: readonly (string | number | boolean)[] | null | undefined): string {
  if (!values || values.length === 0) return NO_VALUE;
  return values.map((value) => String(value)).join(', ');
}

/**
 * Convert a local `datetime-local` value (`YYYY-MM-DDTHH:mm`) to UTC ISO 8601
 * via `new Date(value).toISOString()`. An empty or unparsable value becomes
 * `''` so the read omits it instead of failing.
 */
export function toUtcIso(value: string): string {
  const trimmed = value.trim();
  if (!trimmed) return '';
  const date = new Date(trimmed);
  if (Number.isNaN(date.getTime())) return '';
  return date.toISOString();
}
