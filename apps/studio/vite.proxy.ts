/**
 * Dev-only Vite proxy target guard for the Studio dead-letter view
 * (design D4, Integration › Studio ↔ event hub, Configuration;
 * threat-model S8, I8, V-7, V-9).
 *
 * The dev server forwards the browser's same-origin `/tmf-api/event/*` calls
 * to the dev event hub. The target comes from the non-`VITE_` environment
 * variable named below, read with `process.env` by `vite.config.ts` only, so
 * it is never exposed through `import.meta.env` or the Studio bundle.
 */

/** Environment variable carrying the dev event hub origin (dev server only). */
export const EVENT_HUB_PROXY_TARGET_ENV = 'GALAXY_EVENT_HUB_PROXY_TARGET';

/**
 * Only API Gateway endpoints in us-east-2 may be proxied (AGENTS §7): the
 * hostname is `execute-api.us-east-2.amazonaws.com` or a subdomain of it.
 */
const ALLOWED_HOST_PATTERN = /^([a-z0-9][a-z0-9-]*\.)*execute-api\.us-east-2\.amazonaws\.com$/;

/**
 * Resolve the dev proxy target for `/tmf-api/event`.
 *
 * Returns `null` when the value is unset or blank (no proxy: locally the
 * view's requests fail into its retryable error state). Otherwise returns the
 * parsed URL — `vite.config.ts` proxies to its `origin` — or throws so the dev
 * server refuses to start on an invalid target. There is no silent fallback,
 * and no raw value is echoed into the error message (it could carry userinfo).
 */
export function resolveEventHubProxyTarget(raw: string | undefined): URL | null {
  if (raw === undefined || raw.trim() === '') return null;

  let parsed: URL;
  try {
    parsed = new URL(raw.trim());
  } catch {
    throw new Error('Event hub proxy target is not a valid URL');
  }
  if (parsed.protocol !== 'https:') {
    throw new Error(`Event hub proxy target must use https:// (got "${parsed.protocol}")`);
  }
  if (parsed.username !== '' || parsed.password !== '') {
    throw new Error('Event hub proxy target must not carry credentials (userinfo)');
  }
  if (parsed.pathname !== '/' || parsed.search !== '' || parsed.hash !== '') {
    throw new Error('Event hub proxy target must not carry a path, query or hash');
  }
  if (!ALLOWED_HOST_PATTERN.test(parsed.hostname)) {
    throw new Error(
      `Event hub proxy target host "${parsed.hostname}" is not an execute-api.us-east-2.amazonaws.com endpoint`,
    );
  }
  return parsed;
}
