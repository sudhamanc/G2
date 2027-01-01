/**
 * Dead-letter body helpers (design › UI › Event-type parsing and body
 * rendering; threat-model T3, TB-5).
 *
 * Dead-letter bodies are untrusted text: the event type is read only from the
 * CloudEvents envelope's `body.detail.type`, nothing is fabricated from the
 * row id or the EventBridge `detail-type`, and the body is serialized to a
 * plain string that the view renders as a React text node (never as markup).
 */

/** Explicit placeholder shown when the body is not a parseable event envelope. */
export const UNKNOWN_EVENT_TYPE = 'Unknown event type';

/**
 * Read the CloudEvents event type from `body.detail.type`. Returns the type
 * only when `body` and `body.detail` are non-null objects and `body.detail.type`
 * is a non-empty string; otherwise `null`. Never falls back to `detail-type`
 * or the row id and fabricates nothing.
 */
export function deadLetterEventType(body: unknown): string | null {
  if (body === null || typeof body !== 'object') return null;
  const detail = (body as { detail?: unknown }).detail;
  if (detail === null || typeof detail !== 'object') return null;
  const type = (detail as { type?: unknown }).type;
  if (typeof type === 'string' && type.length > 0) return type;
  return null;
}

/**
 * Serialize the body exactly as returned: `JSON.stringify(body ?? null, null, 2)`
 * (stable 2-space indent, parsed key order preserved), falling back to
 * `String(body)` when serialization throws (for example circular values).
 */
export function deadLetterBodyText(body: unknown): string {
  try {
    const text = JSON.stringify(body ?? null, null, 2);
    return typeof text === 'string' ? text : String(body);
  } catch {
    return String(body);
  }
}
