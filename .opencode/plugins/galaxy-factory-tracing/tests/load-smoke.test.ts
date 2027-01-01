/**
 * Load smoke test (m-0983): opencode loads this plugin through Node's
 * strip-only TypeScript loader, which rejects non-erasable TS syntax
 * (parameter properties, enums, namespaces, decorators) with
 * `ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX` — the plugin then never loads and
 * emits zero traces. The vitest suite compiles TS with a real transformer
 * (esbuild) that supports all of those constructs, so it cannot catch this
 * class of failure; this test imports every plugin module the way opencode
 * does — plain `node`, type stripping only — and fails if any module does
 * not load or the entry does not export a Plugin with `setup`. A canary
 * test proves the loader path is genuinely strip-only (so the smoke tests
 * cannot pass vacuously), and a second leg runs the entry's setup() under
 * the disable switch to prove the plugin initializes, not just parses.
 */
import { execFile, spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

import { describe, expect, it } from "vitest";

const execFileAsync = promisify(execFile);

/** Every module the plugin ships (the entry plus its static/dynamic graph). */
const MODULES = ["index.ts", "credentials.ts", "masking.ts", "runs.ts", "handoff.ts", "log.ts", "install.ts", "packages.ts"];

describe("strip-only load (m-0983: opencode's TS loader is strip-only)", () => {
  it("every plugin module loads under plain node (type stripping, no transformer)", async () => {
    const pluginDir = fileURLToPath(new URL("..", import.meta.url));
    const modulePaths = MODULES.map((name) => `${pluginDir}/${name}`);
    const script = [
      "const modules = " + JSON.stringify(modulePaths) + ";",
      "for (const m of modules) await import(m);",
      "const mod = await import(modules[0]);",
      "if (!mod.default || typeof mod.default.setup !== 'function') {",
      "  throw new Error('plugin entry did not export a Plugin with setup()');",
      "}",
      "console.log('LOADED');",
    ].join("\n");
    const { stdout } = await execFileAsync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: pluginDir,
      timeout: 60_000,
    });
    expect(stdout).toContain("LOADED");
  });
  it("the loader path is genuinely strip-only (a parameter property is rejected)", () => {
    // Canary: if this ever stops failing, the environment changed (e.g. a
    // transforming loader) and the smoke tests above/below would be vacuous.
    const dir = mkdtempSync(join(tmpdir(), "galaxy-strip-canary-"));
    const file = join(dir, "canary.ts");
    writeFileSync(file, "class A { constructor(private readonly x: number) {} }\nconsole.log('NO_REJECTION');\n");
    try {
      const proc = spawnSync(process.execPath, [file], { encoding: "utf8" });
      expect(proc.status).not.toBe(0);
      expect(proc.stderr).toContain("ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX");
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("the plugin entry initializes under strip-only (setup returns a cleanup)", async () => {
    // The disable switch is checked first, so this exercises the real
    // module graph + Plugin.define + setup's entry path without
    // credentials or network — the same init opencode performs at load.
    const pluginDir = fileURLToPath(new URL("..", import.meta.url));
    const script = [
      `const base = ${JSON.stringify(pluginDir)};`,
      'process.env.GALAXY_FACTORY_TRACING_DISABLED = "1";',
      'const mod = await import("file://" + base + "/index.ts");',
      "const cleanup = await mod.default.setup({",
      "  options: {},",
      "  tool: { hook: async () => ({ dispose: async () => {} }) },",
      "  session: { hook: async () => ({ dispose: async () => {} }), context: async () => [] },",
      "  event: { subscribe: async function* () {} },",
      "});",
      'if (typeof cleanup !== "function") { console.error("SETUP_FAILED"); process.exit(1); }',
      "await cleanup();",
      'console.log("STRIP_ONLY_SETUP_OK");',
    ].join("\n");
    const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: pluginDir,
      encoding: "utf8",
    });
    expect(proc.stderr ?? "").not.toContain("ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX");
    expect(proc.status).toBe(0);
    expect(proc.stdout ?? "").toContain("STRIP_ONLY_SETUP_OK");
  });
});
