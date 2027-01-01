/**
 * Make the plugin work in every checkout, and record whether it does.
 *
 * Git copies the plugin into a new worktree without `node_modules`, which left
 * tracing switched off there. A worktree uses the packages of the main
 * checkout instead. The dashboard reads the recorded state and warns when
 * tracing is off. Only `node:` imports: this runs before any package exists.
 */
import { existsSync, mkdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const PLUGIN_PATH = join(".opencode", "plugins", "galaxy-factory-tracing");

/** The checkout this plugin file belongs to. */
export const CHECKOUT = resolve(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");

/** The main checkout of a linked worktree, or null when `checkout` is not one. */
export function mainCheckout(checkout: string): string | null {
  const git = join(checkout, ".git");
  if (!existsSync(git) || !statSync(git).isFile()) return null;
  const gitDir = /^gitdir: (.+)$/m.exec(readFileSync(git, "utf8"))?.[1]?.trim();
  if (!gitDir) return null;
  const linked = resolve(checkout, gitDir);
  const common = join(linked, "commondir");
  if (!existsSync(common)) return null;
  return dirname(resolve(linked, readFileSync(common, "utf8").trim()));
}

/**
 * The `packages.ts` to load: this checkout's own when its packages are installed,
 * else the main checkout's. Linking the packages here instead does not work:
 * OpenCode has already remembered that they are missing. Throws with the fix.
 */
export function depsModule(checkout: string = CHECKOUT): string {
  const main = mainCheckout(checkout);
  for (const dir of [checkout, main]) {
    if (dir && existsSync(join(dir, PLUGIN_PATH, "node_modules"))) {
      return pathToFileURL(join(dir, PLUGIN_PATH, "packages.ts")).href;
    }
  }
  throw new Error(`packages are not installed; run \`npm ci --prefix ${join(main ?? checkout, PLUGIN_PATH)}\``);
}

/** Record whether tracing is on in this checkout. Never throws. */
export function recordState(on: boolean, reason: string, checkout: string = CHECKOUT): void {
  // The plugin's own tests must not change what the dashboard reports.
  if (process.env.VITEST && checkout === CHECKOUT) return;
  try {
    const dir = join(checkout, ".factory", "state");
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, "tracing.json"), `${JSON.stringify({ on, reason, at: new Date().toISOString() })}\n`);
  } catch {
    // The state only feeds a warning.
  }
}
