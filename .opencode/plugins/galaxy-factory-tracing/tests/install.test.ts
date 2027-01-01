import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

import { afterEach, beforeEach, expect, it } from "vitest";

import { depsModule, mainCheckout, recordState } from "../install.ts";

const PLUGIN = ".opencode/plugins/galaxy-factory-tracing";
let dir: string;
let main: string;
let worktree: string;

beforeEach(() => {
  dir = realpathSync(mkdtempSync(join(tmpdir(), "galaxy-tracing-")));
  main = join(dir, "main");
  worktree = join(dir, "worktree");
  mkdirSync(join(main, PLUGIN), { recursive: true });
  writeFileSync(join(main, PLUGIN, "index.ts"), "");
  const git = (...args: string[]) =>
    execFileSync("git", ["-c", "user.name=t", "-c", "user.email=t@example.com", ...args], { cwd: main, stdio: "pipe" });
  git("init", "-q");
  git("add", "-A");
  git("commit", "-qm", "plugin");
  git("worktree", "add", "-q", worktree);
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

it("a worktree uses the main checkout's packages unless it has its own", () => {
  mkdirSync(join(main, PLUGIN, "node_modules", "pkg"), { recursive: true });
  expect(mainCheckout(worktree)).toBe(main);
  expect(depsModule(worktree)).toBe(pathToFileURL(join(main, PLUGIN, "packages.ts")).href);
  mkdirSync(join(worktree, PLUGIN, "node_modules"));
  expect(depsModule(worktree)).toBe(pathToFileURL(join(worktree, PLUGIN, "packages.ts")).href);
});

it("without packages anywhere it says which command installs them", () => {
  expect(mainCheckout(main)).toBeNull();
  expect(() => depsModule(main)).toThrow(`npm ci --prefix ${join(main, PLUGIN)}`);
  expect(() => depsModule(worktree)).toThrow(`npm ci --prefix ${join(main, PLUGIN)}`);
});

it("records whether tracing is on", () => {
  recordState(false, "no packages", worktree);
  expect(JSON.parse(readFileSync(join(worktree, ".factory/state/tracing.json"), "utf8"))).toMatchObject({
    on: false,
    reason: "no packages",
  });
});
