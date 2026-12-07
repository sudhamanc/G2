import { describe, expect, it } from "vitest";

import { parseHandoff } from "../handoff";

// The factory dispatch shape (the message a subagent actually receives).
const DISPATCH_HANDOFF = `FACTORY HANDOFF
change: add-langfuse-observability
stage: build
role: agent-developer
mode: code
WORKTREE: /private/var/folders/example/worktrees/langfuse
goal: Complete build group 1's plugin half.
return: end with the Handoff block defined in AGENTS.md §4.3.`;

describe("parseHandoff", () => {
  it("parses a well-formed factory dispatch block", () => {
    expect(parseHandoff(DISPATCH_HANDOFF)).toEqual({
      change: "add-langfuse-observability",
      stage: "build",
      role: "agent-developer",
    });
  });

  it("parses the design's exact regex shape (change then stage on the next lines)", () => {
    const text = "FACTORY HANDOFF\nchange: my-change\nstage: test\nrole: test-engineer\nnext: factory";
    expect(parseHandoff(text)).toEqual({
      change: "my-change",
      stage: "test",
      role: "test-engineer",
    });
  });

  it("reads role from the AGENTS.md agent: field when role: is absent", () => {
    const text = "FACTORY HANDOFF\nchange: c\nstage: build\nagent: backend-developer\nsummary: done";
    expect(parseHandoff(text)).toEqual({ change: "c", stage: "build", role: "backend-developer" });
  });

  it("tolerates leading whitespace before the header", () => {
    expect(parseHandoff(`\n\n  ${DISPATCH_HANDOFF}`)).toEqual({
      change: "add-langfuse-observability",
      stage: "build",
      role: "agent-developer",
    });
  });

  it("ignores fields after a blank line (prose cannot contribute)", () => {
    const text = `FACTORY HANDOFF
change: c
stage: build
role: agent-developer

Some prose mentioning change: evil and stage: deploy and role: hacker`;
    expect(parseHandoff(text)).toEqual({ change: "c", stage: "build", role: "agent-developer" });
  });

  it("returns null for a non-handoff prompt", () => {
    expect(parseHandoff("Hello, could you run the tests?")).toBeNull();
    expect(parseHandoff("")).toBeNull();
  });

  it("returns null when the header is not on its own line", () => {
    expect(parseHandoff("FACTORY HANDOFFBLOCK\nchange: c\nstage: build\nrole: r")).toBeNull();
  });

  it("returns null when a required field is missing", () => {
    // missing stage
    expect(parseHandoff("FACTORY HANDOFF\nchange: c\nrole: r\n")).toBeNull();
    // missing change
    expect(parseHandoff("FACTORY HANDOFF\nstage: build\nrole: r\n")).toBeNull();
    // missing role AND agent
    expect(parseHandoff("FACTORY HANDOFF\nchange: c\nstage: build\n")).toBeNull();
    // empty value
    expect(parseHandoff("FACTORY HANDOFF\nchange:\nstage: build\nrole: r\n")).toBeNull();
  });

  it("parses the fallback shape: the task tool prompt carrying the handoff text", () => {
    // runs.ts records the task tool's execute.before input per pending
    // dispatch; the handoff text is the task prompt. The prompt starts with
    // the header, so the same parser handles it.
    const taskPrompt = DISPATCH_HANDOFF;
    expect(parseHandoff(taskPrompt)).toEqual({
      change: "add-langfuse-observability",
      stage: "build",
      role: "agent-developer",
    });
  });

  it("handles CRLF line endings", () => {
    const text = "FACTORY HANDOFF\r\nchange: c\r\nstage: build\r\nrole: r\r\n";
    expect(parseHandoff(text)).toEqual({ change: "c", stage: "build", role: "r" });
  });
});
