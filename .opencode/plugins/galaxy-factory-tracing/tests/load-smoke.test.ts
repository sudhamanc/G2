/**
 * Load smoke test (m-0983): opencode loads this plugin through Node's
 * strip-only TypeScript loader, which rejects non-erasable TS syntax
 * (parameter properties, enums, namespaces, decorators) with
 * `ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX` — the plugin then never loads and
 * emits zero traces. The vitest suite compiles TS with a real transformer
 * (esbuild) that supports all of those constructs, so it cannot catch this
 * class of failure; this test imports every plugin module the way opencode
 * does — plain `node`, type stripping only — and fails if any module does
 * not load or the entry does not export a Plugin with `setup`.
 */
import { execFile } from "node:child_process";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

import { describe, expect, it } from "vitest";

const execFileAsync = promisify(execFile);

/** Every module the plugin ships (the entry plus its static/dynamic graph). */
const MODULES = ["index.ts", "credentials.ts", "masking.ts", "runs.ts", "handoff.ts", "log.ts"];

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
});
