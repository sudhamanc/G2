/**
 * Response guards (design › UI › Response guards; threat-model I8): a non-JSON
 * 200 (the SPA fallback `index.html` served by an un-forwarded hosted
 * distribution) must be rejected as a retryable error — never treated as data
 * and never as an empty list. The thrown plain `Error` carries no correlation
 * id, so the error state renders `correlationId=null` with Retry.
 */
export function expectList<T>(data: unknown, interfaceName: string): T[] {
  if (!Array.isArray(data)) {
    throw new Error(
      `The ${interfaceName} interface returned an unexpected response (not a JSON array). ` +
        'If this Studio is hosted and the API path is not forwarded, run Studio locally through the dev proxy.',
    );
  }
  return data as T[];
}

export function expectRecord<T>(data: unknown, interfaceName: string): T {
  if (
    data === null ||
    typeof data !== 'object' ||
    Array.isArray(data) ||
    typeof (data as { id?: unknown }).id !== 'string'
  ) {
    throw new Error(
      `The ${interfaceName} interface returned an unexpected response (not a JSON object).`,
    );
  }
  return data as T;
}
