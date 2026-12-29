/**
 * AppSync Events channel path builders (design › UI › Shared live-events
 * module; threat-model T1, ADV-3).
 *
 * AWS AppSync Events channel segments must match
 * `^[A-Za-z0-9](?:[A-Za-z0-9-]{0,48}[A-Za-z0-9])?$` — 1–50 characters,
 * alphanumeric first and last, dash only in the middle. A value that does not
 * match returns null so the caller skips the subscription and relies on the
 * ≤ 30 s fallback poll (no subscribe frame is sent).
 */
export const OPS_FALLOUT_CHANNEL = '/ops/fallout';

const SEGMENT_PATTERN = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,48}[A-Za-z0-9])?$/;

function validSegment(value: string): string | null {
  return SEGMENT_PATTERN.test(value) ? value : null;
}

export function orderChannel(orderId: string): string | null {
  const segment = validSegment(orderId);
  return segment === null ? null : `/orders/${segment}`;
}

export function projectChannel(projectId: string): string | null {
  const segment = validSegment(projectId);
  return segment === null ? null : `/projects/${segment}`;
}

/** `/users/{userId}/<suffix>`; the suffix defaults to the Portal follow-ups channel. */
export function userChannel(userId: string, suffix = 'followups'): string | null {
  const userSegment = validSegment(userId);
  const suffixSegment = validSegment(suffix);
  if (userSegment === null || suffixSegment === null) return null;
  return `/users/${userSegment}/${suffixSegment}`;
}
