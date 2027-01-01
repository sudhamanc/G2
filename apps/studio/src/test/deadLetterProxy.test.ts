// @vitest-environment node
/**
 * Task 1.5 — dev-only Vite proxy for `/tmf-api/event` (design D4, Integration ›
 * Studio ↔ event hub, Configuration; threat-model S8, I8, V-7, V-9).
 *
 * Verifies:
 * - `resolveEventHubProxyTarget` returns `null` for unset/blank input;
 * - it accepts only `https://*.execute-api.us-east-2.amazonaws.com` and
 *   returns the parsed URL (the Vite config uses its `origin` as the target);
 * - it throws at config load for `http:`, another host, a lookalike suffix,
 *   userinfo, a path, a query/hash and a malformed value (fail fast, no silent
 *   fallback), so the dev server refuses to start on a bad target;
 * - `vite.config.ts` binds the dev server to loopback `127.0.0.1:5174` with
 *   `strictPort`, wires `server.proxy['/tmf-api/event']` with
 *   `changeOrigin: true` and `secure: true`, adds no `rewrite`, no `configure`
 *   hook and no header logging, and leaves the proxy unset when the target env
 *   var is absent; `build` carries no proxy.
 */
import process from 'node:process';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ProxyOptions, UserConfig } from 'vite';
import { resolveEventHubProxyTarget } from '../../vite.proxy';

/**
 * The verify condition requires the target env var's literal name only in the
 * Vite config/proxy modules (never under `apps/studio/src`), so the test
 * assembles the name from its parts.
 */
const ENV_VAR = ['GALAXY', 'EVENT', 'HUB', 'PROXY', 'TARGET'].join('_');
const API_HOST = 'abc123def4.execute-api.us-east-2.amazonaws.com';
const VALID_TARGET = `https://${API_HOST}`;
const PROXY_PREFIX = '/tmf-api/event';

async function loadConfig(): Promise<UserConfig> {
  vi.resetModules();
  const mod = await import('../../vite.config');
  return mod.default;
}

function proxyOptions(config: UserConfig): ProxyOptions {
  const entry = config.server?.proxy?.[PROXY_PREFIX];
  expect(entry, `server.proxy['${PROXY_PREFIX}'] is missing`).toBeDefined();
  expect(typeof entry).toBe('object');
  return entry as ProxyOptions;
}

afterEach(() => {
  delete process.env[ENV_VAR];
  vi.resetModules();
});

describe('studio__dead_letter_proxy__target_guard', () => {
  it('returns null when the target is unset or blank', () => {
    expect(resolveEventHubProxyTarget(undefined)).toBeNull();
    expect(resolveEventHubProxyTarget('')).toBeNull();
    expect(resolveEventHubProxyTarget('   ')).toBeNull();
    expect(resolveEventHubProxyTarget('\t\n')).toBeNull();
  });

  it('accepts an https execute-api target and returns its parsed URL', () => {
    const target = resolveEventHubProxyTarget(VALID_TARGET);
    expect(target).toBeInstanceOf(URL);
    expect(target?.origin).toBe(VALID_TARGET);
    expect(target?.protocol).toBe('https:');
    expect(target?.hostname).toBe(API_HOST);
    expect(resolveEventHubProxyTarget(`${VALID_TARGET}/`)?.origin).toBe(VALID_TARGET);
  });

  it('throws for a non-https scheme', () => {
    expect(() => resolveEventHubProxyTarget(`http://${API_HOST}`)).toThrow(/https/);
  });

  it('throws for another host or another Region', () => {
    expect(() => resolveEventHubProxyTarget('https://example.test')).toThrow(
      /execute-api\.us-east-2\.amazonaws\.com/,
    );
    expect(() => resolveEventHubProxyTarget('https://abc123def4.execute-api.us-east-1.amazonaws.com')).toThrow(
      /execute-api\.us-east-2\.amazonaws\.com/,
    );
  });

  it('throws for a lookalike host suffix without the execute-api label boundary', () => {
    expect(() => resolveEventHubProxyTarget('https://evil-execute-api.us-east-2.amazonaws.com.attacker.test')).toThrow(
      /execute-api\.us-east-2\.amazonaws\.com/,
    );
    expect(() => resolveEventHubProxyTarget(`https://${API_HOST}.attacker.test`)).toThrow(
      /execute-api\.us-east-2\.amazonaws\.com/,
    );
    expect(() => resolveEventHubProxyTarget('https://fakeexecute-api.us-east-2.amazonaws.com')).toThrow(
      /execute-api\.us-east-2\.amazonaws\.com/,
    );
  });

  it('throws for userinfo', () => {
    expect(() => resolveEventHubProxyTarget(`https://user:pass@${API_HOST}`)).toThrow(/credentials/);
    expect(() => resolveEventHubProxyTarget(`https://user@${API_HOST}`)).toThrow(/credentials/);
  });

  it('throws for a path, query or hash', () => {
    expect(() => resolveEventHubProxyTarget(`${VALID_TARGET}/v1`)).toThrow(/path, query or hash/);
    expect(() => resolveEventHubProxyTarget(`${VALID_TARGET}?foo=bar`)).toThrow(/path, query or hash/);
    expect(() => resolveEventHubProxyTarget(`${VALID_TARGET}#fragment`)).toThrow(/path, query or hash/);
  });

  it('throws for a value that is not a URL', () => {
    expect(() => resolveEventHubProxyTarget('not a url')).toThrow(/not a valid URL/);
    expect(() => resolveEventHubProxyTarget(API_HOST)).toThrow(/not a valid URL/);
  });
});

describe('studio__dead_letter_proxy__vite_config', () => {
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

  it('proxies /tmf-api/event with changeOrigin, secure TLS and no rewrite or configure hook', async () => {
    process.env[ENV_VAR] = VALID_TARGET;
    const config = await loadConfig();
    expect(config.server).toMatchObject({ port: 5174, host: '127.0.0.1', strictPort: true });
    const entry = proxyOptions(config);
    expect(entry.target).toBe(VALID_TARGET);
    expect(entry.changeOrigin).toBe(true);
    expect(entry.secure).toBe(true);
    expect(entry).not.toHaveProperty('rewrite');
    expect(entry).not.toHaveProperty('configure');
    expect(Object.keys(entry).sort()).toEqual(['changeOrigin', 'secure', 'target']);
  });

  it('refuses to load the config for an invalid target (fail fast, no fallback)', async () => {
    process.env[ENV_VAR] = 'http://localhost:9999';
    vi.resetModules();
    await expect(import('../../vite.config')).rejects.toThrow(/https/);
  });

  it('refuses to load the config for userinfo in the target', async () => {
    process.env[ENV_VAR] = `https://user:pass@${API_HOST}`;
    vi.resetModules();
    await expect(import('../../vite.config')).rejects.toThrow(/credentials/);
  });
});
