import { execFileSync } from "node:child_process";
import { existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { afterEach, beforeEach, expect, it } from "vitest";

import { ensurePackages, mainCheckout, recordState } from "../install.ts";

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
  writeFileSync(join(main, PLUGIN, ".gitignore"), readFileSync(new URL("../.gitignore", import.meta.url)));
  const git = (...args: string[]) =>
    execFileSync("git", ["-c", "user.name=t", "-c", "user.email=t@example.com", ...args], { cwd: main, stdio: "pipe" });
  git("init", "-q");
  git("add", "-A");
  git("commit", "-qm", "plugin");
  git("worktree", "add", "-q", worktree);
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

it("a worktree uses the main checkout's packages, and Git ignores the link", () => {
  mkdirSync(join(main, PLUGIN, "node_modules", "pkg"), { recursive: true });
  expect(mainCheckout(worktree)).toBe(main);
  ensurePackages(worktree);
  ensurePackages(worktree);
  expect(lstatSync(join(worktree, PLUGIN, "node_modules")).isSymbolicLink()).toBe(true);
  expect(existsSync(join(worktree, PLUGIN, "node_modules", "pkg"))).toBe(true);
  expect(execFileSync("git", ["status", "--porcelain"], { cwd: worktree, encoding: "utf8" })).toBe("");
});

it("without packages anywhere it says which command installs them", () => {
  expect(mainCheckout(main)).toBeNull();
  expect(() => ensurePackages(main)).toThrow(`npm ci --prefix ${join(main, PLUGIN)}`);
  expect(() => ensurePackages(worktree)).toThrow(`npm ci --prefix ${join(main, PLUGIN)}`);
});

it("records whether tracing is on", () => {
  recordState(false, "no packages", worktree);
  expect(JSON.parse(readFileSync(join(worktree, ".factory/state/tracing.json"), "utf8"))).toMatchObject({
    on: false,
    reason: "no packages",
  });
});
