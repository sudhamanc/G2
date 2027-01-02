/**
 * Dev-only Vite proxy target guards for Studio: the dead-letter view's event
 * hub (design D4) and the model-registry screen (design D7, Integration › Dev
 * proxy, Configuration; threat-model S8, I8, V-7, V-9, S4, R3, V-8).
 *
 * The dev server forwards the browser's same-origin `/tmf-api/event/*` and
 * `/tmf-api/modelRegistryManagement/*` calls to the dev event hub and the dev
 * model-registry API. Each target comes from the non-`VITE_` environment
 * variable named below, read with `process.env` by `vite.config.ts` only, so
 * it is never exposed through `import.meta.env` or the Studio bundle.
 */

/** Environment variable carrying the dev event hub origin (dev server only). */
export const EVENT_HUB_PROXY_TARGET_ENV = 'GALAXY_EVENT_HUB_PROXY_TARGET';

/** Environment variable carrying the dev model-registry origin (dev server only). */
export const MODEL_REGISTRY_PROXY_TARGET_ENV = 'GALAXY_MODEL_REGISTRY_PROXY_TARGET';

/**
 * Only API Gateway endpoints in us-east-2 may be proxied (AGENTS §7): the
 * hostname is `execute-api.us-east-2.amazonaws.com` or a subdomain of it.
 */
const ALLOWED_HOST_PATTERN = /^([a-z0-9][a-z0-9-]*\.)*execute-api\.us-east-2\.amazonaws\.com$/;

type ProxySubject = 'Event hub' | 'Model registry';

/**
 * Shared guard for both dev proxy targets.
 *
 * Returns `null` when the value is unset or blank (no proxy: locally the
 * view's requests fail into its retryable error state). Otherwise returns the
 * parsed URL — `vite.config.ts` proxies to its `origin` — or throws so the dev
 * server refuses to start on an invalid target. There is no silent fallback,
 * and no raw value is echoed into the error message (it could carry userinfo).
 */
function resolveGuardedProxyTarget(raw: string | undefined, subject: ProxySubject): URL | null {
  if (raw === undefined || raw.trim() === '') return null;

  let parsed: URL;
  try {
    parsed = new URL(raw.trim());
  } catch {
    throw new Error(`${subject} proxy target is not a valid URL`);
  }
  if (parsed.protocol !== 'https:') {
    throw new Error(`${subject} proxy target must use https:// (got "${parsed.protocol}")`);
  }
  if (parsed.username !== '' || parsed.password !== '') {
    throw new Error(`${subject} proxy target must not carry credentials (userinfo)`);
  }
  if (parsed.pathname !== '/' || parsed.search !== '' || parsed.hash !== '') {
    throw new Error(`${subject} proxy target must not carry a path, query or hash`);
  }
  if (!ALLOWED_HOST_PATTERN.test(parsed.hostname)) {
    throw new Error(
      `${subject} proxy target host "${parsed.hostname}" is not an execute-api.us-east-2.amazonaws.com endpoint`,
    );
  }
  return parsed;
}

/**
 * Resolve the dev proxy target for `/tmf-api/event`.
 */
export function resolveEventHubProxyTarget(raw: string | undefined): URL | null {
  return resolveGuardedProxyTarget(raw, 'Event hub');
}

/**
 * Resolve the dev proxy target for `/tmf-api/modelRegistryManagement`.
 *
 * Same guard as the event hub: unset/blank ⇒ null (no proxy); otherwise the
 * parsed https:// URL of an execute-api.us-east-2.amazonaws.com host with no
 * userinfo, path, query or hash, or a throw (dev server refuses to start).
 */
export function resolveModelRegistryProxyTarget(raw: string | undefined): URL | null {
  return resolveGuardedProxyTarget(raw, 'Model registry');
}
