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

  it("SEC-LF-01: rejects change/stage/role that are not identifier-shaped", () => {
    // These values become UNMASKED span names / trace tags (runs.ts), so
    // arbitrary content must never pass: spaces/prose, punctuation outside
    // [A-Za-z0-9._-], and over-long values all reject the whole block.
    expect(parseHandoff("FACTORY HANDOFF\nchange: add evil thing\nstage: build\nrole: r\n")).toBeNull();
    expect(parseHandoff("FACTORY HANDOFF\nchange: c\nstage: build; rm -rf /\nrole: r\n")).toBeNull();
    expect(parseHandoff("FACTORY HANDOFF\nchange: c\nstage: build\nrole: hacker@example\n")).toBeNull();
    expect(parseHandoff(`FACTORY HANDOFF\nchange: ${"a".repeat(81)}\nstage: build\nrole: r\n`)).toBeNull();
    // Boundary-valid shapes pass: 80 chars, dots/underscores/dashes.
    expect(
      parseHandoff(`FACTORY HANDOFF\nchange: ${"a".repeat(80)}\nstage: build\nrole: agent_2.0-x\n`),
    ).toEqual({ change: "a".repeat(80), stage: "build", role: "agent_2.0-x" });
  });

  it("handles CRLF line endings", () => {
    const text = "FACTORY HANDOFF\r\nchange: c\r\nstage: build\r\nrole: r\r\n";
    expect(parseHandoff(text)).toEqual({ change: "c", stage: "build", role: "r" });
  });
});

// m-0985: opencode 2.4.5 prepends this exact line to every child
// session's first user message (the real shape the plugin sees in
// production — the fixtures above use the unpreambled dispatch text).
describe("parseHandoff — opencode subagent preamble (m-0985)", () => {
  const PREAMBLE = "You are a subagent spawned by another session.";

  it("parses a child first message carrying the known preamble (the real opencode shape)", () => {
    expect(parseHandoff(`${PREAMBLE}\n${DISPATCH_HANDOFF}`)).toEqual({
      change: "add-langfuse-observability",
      stage: "build",
      role: "agent-developer",
    });
  });

  it("tolerates blank lines between the preamble and the header", () => {
    expect(parseHandoff(`${PREAMBLE}\n\n  ${DISPATCH_HANDOFF}`)).toEqual({
      change: "add-langfuse-observability",
      stage: "build",
      role: "agent-developer",
    });
  });

  it("handles CRLF after the preamble", () => {
    const text = `${PREAMBLE}\r\nFACTORY HANDOFF\r\nchange: c\r\nstage: build\r\nrole: r\r\n`;
    expect(parseHandoff(text)).toEqual({ change: "c", stage: "build", role: "r" });
  });

  it("rejects extra text on the preamble's own line (bounded: the known line only)", () => {
    expect(parseHandoff(`${PREAMBLE} FACTORY HANDOFF\nchange: c\nstage: build\nrole: r\n`)).toBeNull();
    expect(
      parseHandoff(`You are a subagent spawned by another session. Really.\n${DISPATCH_HANDOFF}`),
    ).toBeNull();
  });

  it("rejects when the preamble is followed by non-handoff content", () => {
    expect(parseHandoff(`${PREAMBLE}\nPlease run the tests.`)).toBeNull();
  });

  it("rejects the preamble alone", () => {
    expect(parseHandoff(PREAMBLE)).toBeNull();
    expect(parseHandoff(`${PREAMBLE}\n`)).toBeNull();
  });
});

// m-0985: opencode 2.4.5 prepends the subagent preamble to every child
// session's first user message, so the real production shape is
// preamble + FACTORY HANDOFF block. These tests pin the real shapes —
// the fixtures above use unpreambled prompts, which is exactly the
// test-environment divergence that let the defect through.
describe("parseHandoff — opencode 2.4.5 subagent preamble (m-0985)", () => {
  const PREAMBLE = "You are a subagent spawned by another session.";

  it("parses a preambled first message (the real opencode 2.4.5 shape)", () => {
    const text = `${PREAMBLE}\n${DISPATCH_HANDOFF}`;
    expect(parseHandoff(text)).toEqual({
      change: "add-langfuse-observability",
      stage: "build",
      role: "agent-developer",
    });
  });

  it("parses the preamble followed by blank line(s) before the header", () => {
    expect(parseHandoff(`${PREAMBLE}\n\n\n${DISPATCH_HANDOFF}`)).toEqual({
      change: "add-langfuse-observability",
      stage: "build",
      role: "agent-developer",
    });
  });

  it("parses the preamble with CRLF line endings", () => {
    const text = "FACTORY HANDOFF\r\nchange: c\r\nstage: build\r\nrole: r\r\n";
    expect(parseHandoff(`${PREAMBLE}\r\n${text}`)).toEqual({ change: "c", stage: "build", role: "r" });
  });

  it("rejects extra text on the preamble's own line (bounded: only the known preamble)", () => {
    // The preamble must be the whole line — appended prose means the block
    // does not start the message after the known preamble.
    expect(parseHandoff(`${PREAMBLE} Now please also read this.\n${DISPATCH_HANDOFF}`)).toBeNull();
  });

  it("rejects arbitrary prose before the header (only the known preamble is tolerated)", () => {
    expect(parseHandoff(`Sure thing! Here is your task.\n${DISPATCH_HANDOFF}`)).toBeNull();
    expect(parseHandoff(`You are a subagent spawned by another session. Extra.\n${DISPATCH_HANDOFF}`)).toBeNull();
  });

  it("the preamble alone (no handoff block after it) is not a handoff", () => {
    expect(parseHandoff(PREAMBLE)).toBeNull();
    expect(parseHandoff(`${PREAMBLE}\nJust do your best.`)).toBeNull();
  });
});
