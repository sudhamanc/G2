/**
 * Model-registry formatters and small view helpers (design › UI › Rendering
 * conventions › Formatters; task 2.2; threat-model I1, I3).
 *
 * - `formatValue(value)` renders `null`/`undefined` as `—` and booleans/numbers
 *   as `String(value)`; `formatChangedField(change)` renders
 *   `${field}: ${formatValue(oldValue)} → ${formatValue(newValue)}`;
 *   `formatTimestamp(iso)` renders the platform's UTC ISO string verbatim (or
 *   `—` when absent); `formatList` renders an empty list as `—`.
 * - No date library is used and no server string is transformed into markup:
 *   every formatted value is a plain React text child.
 * - Tone helpers map profile state (`active` → success, `inactive` → cancelled),
 *   connectivity status (`healthy` → success, `unhealthy` → danger) and audit
 *   outcome (`success` → success, otherwise danger) to the delivered
 *   `StatusBadge` tones, so status is never conveyed by colour alone.
 */
import type { StatusTone } from '@galaxy/ui-kit';

/** Rendered when a value is absent (design › UI › Rendering conventions). */
export const NO_VALUE = '—';

export type ChangeValue = string | number | boolean | null | undefined;

export interface ChangedFieldView {
  readonly field: string;
  readonly oldValue?: ChangeValue;
  readonly newValue?: ChangeValue;
}

/** `null`/`undefined` → `—`; booleans and numbers rendered with `String(value)`. */
export function formatValue(value: ChangeValue): string {
  if (value === null || value === undefined) return NO_VALUE;
  return String(value);
}

/** One changed-field line: `${field}: ${formatValue(oldValue)} → ${formatValue(newValue)}`. */
export function formatChangedField(change: ChangedFieldView): string {
  return `${change.field}: ${formatValue(change.oldValue)} → ${formatValue(change.newValue)}`;
}

/** The platform's UTC ISO string verbatim, or `—` when absent. */
export function formatTimestamp(iso: string | null | undefined): string {
  if (iso === null || iso === undefined || iso === '') return NO_VALUE;
  return iso;
}

/** A list rendered comma-separated, or `—` when empty/absent. */
export function formatList(items: readonly string[] | null | undefined): string {
  if (!items || items.length === 0) return NO_VALUE;
  return items.join(', ');
}

/** Profile state → StatusBadge tone: `active` success, `inactive` cancelled. */
export function profileStateTone(state: string): StatusTone {
  return state === 'active' ? 'success' : 'cancelled';
}

/** Connectivity status → StatusBadge tone: `healthy` success, `unhealthy` danger. */
export function connectivityStatusTone(status: string): StatusTone {
  return status === 'healthy' ? 'success' : 'danger';
}

/** Platform audit outcome → StatusBadge tone: `success` success, otherwise danger. */
export function auditOutcomeTone(outcome: string): StatusTone {
  return outcome === 'success' ? 'success' : 'danger';
}

/**
 * Test id of the profile's activate/deactivate confirmation trigger: an active
 * profile offers deactivate, an inactive one offers activate.
 */
export function profileStateTriggerTestId(profile: { readonly id: string; readonly state: string }): string {
  return profile.state === 'active'
    ? `model-profile-deactivate-${profile.id}`
    : `model-profile-activate-${profile.id}`;
}

/**
 * Look a profile name up by id. The connectivity test result carries only the
 * tested profile's id reference, so the screen resolves the name from the
 * loaded profiles list.
 */
export function profileNameForId(
  profiles: readonly { readonly id: string; readonly name: string }[],
  profileId: string,
): string | null {
  const match = profiles.find((profile) => profile.id === profileId);
  return match ? match.name : null;
}
