// @vitest-environment node
/**
 * Task 1.3 — dev-only Vite proxy for `/tmf-api/modelRegistryManagement`
 * (design D7, Integration › Dev proxy, Configuration; threat-model S4, R3, V-8).
 *
 * Verifies:
 * - `resolveModelRegistryProxyTarget` returns `null` for unset/blank input;
 * - it accepts only `https://*.execute-api.us-east-2.amazonaws.com` and
 *   returns the parsed URL (the Vite config uses its `origin` as the target);
 * - it throws at config load for `http:`, another host, another Region, a
 *   lookalike suffix, userinfo, a path, a query/hash and a malformed value
 *   (fail fast, no silent fallback), so the dev server refuses to start on a
 *   bad target;
 * - an error message never echoes the raw target (which could carry userinfo);
 * - `vite.config.ts` exposes `server.proxy['/tmf-api/modelRegistryManagement']`
 *   with `target`, `changeOrigin: true`, `secure: true`, no `rewrite` and no
 *   `configure` hook, leaves the proxy unset when the target is absent, keeps
 *   the delivered `/tmf-api/event` entry, port `5174`, loopback host and
 *   `strictPort`, and `build` carries no proxy;
 * - the target env var name is non-`VITE_`, is assembled from parts here and
 *   does not occur anywhere under `apps/studio/src`, and no `VITE_` variable
 *   carries the proxy target.
 */
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ProxyOptions, UserConfig } from 'vite';
import {
  MODEL_REGISTRY_PROXY_TARGET_ENV,
  resolveEventHubProxyTarget,
  resolveModelRegistryProxyTarget,
} from '../../vite.proxy';

/**
 * The verify condition requires the target env var's literal name only in the
 * Vite config/proxy modules (never under `apps/studio/src`), so the test
 * assembles the name from its parts.
 */
const ENV_VAR = ['GALAXY', 'MODEL', 'REGISTRY', 'PROXY', 'TARGET'].join('_');
const EVENT_HUB_ENV_VAR = ['GALAXY', 'EVENT', 'HUB', 'PROXY', 'TARGET'].join('_');
const API_HOST = 'abc123def4.execute-api.us-east-2.amazonaws.com';
const VALID_TARGET = `https://${API_HOST}`;
const PROXY_PREFIX = '/tmf-api/modelRegistryManagement';
const EVENT_HUB_PREFIX = '/tmf-api/event';
const SRC_DIR = path.resolve(import.meta.dirname, '..');

async function loadConfig(): Promise<UserConfig> {
  vi.resetModules();
  const mod = await import('../../vite.config');
  return mod.default;
}

function proxyOptions(config: UserConfig, prefix: string): ProxyOptions {
  const entry = config.server?.proxy?.[prefix];
  expect(entry, `server.proxy['${prefix}'] is missing`).toBeDefined();
  expect(typeof entry).toBe('object');
  return entry as ProxyOptions;
}

function collectFiles(dir: string): string[] {
  const files: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) files.push(...collectFiles(full));
    else if (entry.isFile()) files.push(full);
  }
  return files;
}

function errorMessageOf(fn: () => unknown): string {
  try {
    fn();
  } catch (err) {
    return (err as Error).message;
  }
  throw new Error('expected the call to throw');
}

afterEach(() => {
  delete process.env[ENV_VAR];
  delete process.env[EVENT_HUB_ENV_VAR];
  delete process.env[`VITE_${ENV_VAR}`];
  vi.resetModules();
});

describe('studio__model_registry_proxy__target_guard', () => {
  it('returns null when the target is unset or blank', () => {
    expect(resolveModelRegistryProxyTarget(undefined)).toBeNull();
    expect(resolveModelRegistryProxyTarget('')).toBeNull();
    expect(resolveModelRegistryProxyTarget('   ')).toBeNull();
    expect(resolveModelRegistryProxyTarget('\t\n')).toBeNull();
  });

  it('accepts an https execute-api target and returns its parsed URL', () => {
    const target = resolveModelRegistryProxyTarget(VALID_TARGET);
    expect(target).toBeInstanceOf(URL);
    expect(target?.origin).toBe(VALID_TARGET);
    expect(target?.protocol).toBe('https:');
    expect(target?.hostname).toBe(API_HOST);
    expect(resolveModelRegistryProxyTarget(`${VALID_TARGET}/`)?.origin).toBe(VALID_TARGET);
  });

  it('throws for a non-https scheme', () => {
    expect(() => resolveModelRegistryProxyTarget(`http://${API_HOST}`)).toThrow(/https/);
  });

  it('throws for another host or another Region', () => {
    expect(() => resolveModelRegistryProxyTarget('https://example.test')).toThrow(
      /execute-api\.us-east-2\.amazonaws\.com/,
    );
    expect(() =>
      resolveModelRegistryProxyTarget('https://abc123def4.execute-api.us-east-1.amazonaws.com'),
    ).toThrow(/execute-api\.us-east-2\.amazonaws\.com/);
  });

  it('throws for a lookalike host suffix without the execute-api label boundary', () => {
    expect(() =>
      resolveModelRegistryProxyTarget('https://evil-execute-api.us-east-2.amazonaws.com.attacker.test'),
    ).toThrow(/execute-api\.us-east-2\.amazonaws\.com/);
    expect(() => resolveModelRegistryProxyTarget(`https://${API_HOST}.attacker.test`)).toThrow(
      /execute-api\.us-east-2\.amazonaws\.com/,
    );
    expect(() => resolveModelRegistryProxyTarget('https://fakeexecute-api.us-east-2.amazonaws.com')).toThrow(
      /execute-api\.us-east-2\.amazonaws\.com/,
    );
  });

  it('throws for userinfo', () => {
    expect(() => resolveModelRegistryProxyTarget(`https://user:pass@${API_HOST}`)).toThrow(/credentials/);
    expect(() => resolveModelRegistryProxyTarget(`https://user@${API_HOST}`)).toThrow(/credentials/);
  });

  it('throws for a path, query or hash', () => {
    expect(() => resolveModelRegistryProxyTarget(`${VALID_TARGET}/v1`)).toThrow(/path, query or hash/);
    expect(() => resolveModelRegistryProxyTarget(`${VALID_TARGET}?foo=bar`)).toThrow(/path, query or hash/);
    expect(() => resolveModelRegistryProxyTarget(`${VALID_TARGET}#fragment`)).toThrow(/path, query or hash/);
  });

  it('throws for a value that is not a URL', () => {
    expect(() => resolveModelRegistryProxyTarget('not a url')).toThrow(/not a valid URL/);
    expect(() => resolveModelRegistryProxyTarget(API_HOST)).toThrow(/not a valid URL/);
  });

  it('never echoes the raw target in an error message', () => {
    const rawWithCredentials = `https://user:pass@${API_HOST}`;
    const message = errorMessageOf(() => resolveModelRegistryProxyTarget(rawWithCredentials));
    expect(message).toMatch(/credentials/);
    expect(message).toMatch(/Model registry/);
    expect(message).not.toContain('user:pass');
    expect(message).not.toContain(rawWithCredentials);
  });

  it('keeps the delivered event-hub resolver behaviour and names its subject', () => {
    expect(resolveEventHubProxyTarget(VALID_TARGET)?.origin).toBe(VALID_TARGET);
    expect(resolveEventHubProxyTarget(undefined)).toBeNull();
    const message = errorMessageOf(() => resolveEventHubProxyTarget(`https://user:pass@${API_HOST}`));
    expect(message).toMatch(/Event hub/);
    expect(message).toMatch(/credentials/);
    expect(message).not.toContain('user:pass');
  });

  it('exposes a non-VITE_ env var name that does not occur under apps/studio/src', () => {
    expect(MODEL_REGISTRY_PROXY_TARGET_ENV).toBe(ENV_VAR);
    expect(ENV_VAR.startsWith('VITE_')).toBe(false);
    expect(MODEL_REGISTRY_PROXY_TARGET_ENV.startsWith('VITE_')).toBe(false);

    const files = collectFiles(SRC_DIR);
    expect(files.length).toBeGreaterThan(0);
    const offenders = files.filter((file) => readFileSync(file, 'utf8').includes(ENV_VAR));
    expect(offenders).toEqual([]);

    const viteEnvPattern = /\bVITE_[A-Z][A-Z0-9_]*\b/g;
    const viteProxyOffenders = files.filter((file) =>
      Array.from(readFileSync(file, 'utf8').matchAll(viteEnvPattern)).some((m) => m[0].includes('PROXY')),
    );
    expect(viteProxyOffenders).toEqual([]);
  });
});

describe('studio__model_registry_proxy__vite_config', () => {
  it('binds the dev server to loopback and leaves the proxy unset when the target is absent', async () => {
    const config = await loadConfig();
    expect(config.server).toMatchObject({ port: 5174, host: '127.0.0.1', strictPort: true });
    expect(config.server?.proxy).toBeUndefined();
    expect(config.build).not.toHaveProperty('proxy');
  });

  it('treats a blank target as absent', async () => {
    process.env[ENV_VAR] = '   ';
    const config = await loadConfig();
    expect(config.server?.proxy).toBeUndefined();
  });

  it('ignores a VITE_ prefixed variable carrying the proxy target', async () => {
    process.env[`VITE_${ENV_VAR}`] = VALID_TARGET;
    const config = await loadConfig();
    expect(config.server?.proxy).toBeUndefined();
  });

  it('proxies /tmf-api/modelRegistryManagement with changeOrigin, secure TLS and no rewrite or configure hook', async () => {
    process.env[ENV_VAR] = VALID_TARGET;
    const config = await loadConfig();
    expect(config.server).toMatchObject({ port: 5174, host: '127.0.0.1', strictPort: true });
    const entry = proxyOptions(config, PROXY_PREFIX);
    expect(entry.target).toBe(VALID_TARGET);
    expect(entry.changeOrigin).toBe(true);
    expect(entry.secure).toBe(true);
    expect(entry).not.toHaveProperty('rewrite');
    expect(entry).not.toHaveProperty('configure');
    expect(Object.keys(entry).sort()).toEqual(['changeOrigin', 'secure', 'target']);
    expect(config.server?.proxy).not.toHaveProperty(EVENT_HUB_PREFIX);
    expect(config.build).not.toHaveProperty('proxy');
  });

  it('keeps the delivered /tmf-api/event proxy entry beside the model-registry entry', async () => {
    process.env[ENV_VAR] = VALID_TARGET;
    process.env[EVENT_HUB_ENV_VAR] = VALID_TARGET;
    const config = await loadConfig();
    const eventEntry = proxyOptions(config, EVENT_HUB_PREFIX);
    expect(eventEntry).toMatchObject({ target: VALID_TARGET, changeOrigin: true, secure: true });
    expect(Object.keys(eventEntry).sort()).toEqual(['changeOrigin', 'secure', 'target']);
    const registryEntry = proxyOptions(config, PROXY_PREFIX);
    expect(registryEntry).toMatchObject({ target: VALID_TARGET, changeOrigin: true, secure: true });
    expect(Object.keys(registryEntry).sort()).toEqual(['changeOrigin', 'secure', 'target']);
  });

  it('refuses to load the config for an invalid target (fail fast, no fallback)', async () => {
    process.env[ENV_VAR] = 'http://localhost:9999';
    vi.resetModules();
    await expect(import('../../vite.config')).rejects.toThrow(/https/);
  });

  it('refuses to load the config for userinfo in the target without echoing it', async () => {
    const raw = `https://user:pass@${API_HOST}`;
    process.env[ENV_VAR] = raw;
    vi.resetModules();
    let message = '';
    try {
      await import('../../vite.config');
      throw new Error('expected vite.config to reject the target');
    } catch (err) {
      message = (err as Error).message;
    }
    expect(message).toMatch(/credentials/);
    expect(message).toMatch(/Model registry/);
    expect(message).not.toContain('user:pass');
    expect(message).not.toContain(raw);
  });
});
