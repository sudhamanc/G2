import { describe, expect, it } from "vitest";

import { parseHandoff } from "../handoff";
import { logError, logInfo, logWarn } from "../log";
import { mask, MASK_ERROR_SENTINEL } from "../masking";
import { maxObservationChars, truncateForObservation } from "../runs";

describe("skeleton (task 1.2)", () => {
  it("log helpers emit the plugin prefix", () => {
    const lines: string[] = [];
    const original = console.error;
    console.error = (line: string) => {
      lines.push(line);
    };
    try {
      logInfo("info");
      logWarn("warn");
      logError("error", new Error("boom"));
    } finally {
      console.error = original;
    }
    expect(lines).toHaveLength(3);
    for (const line of lines) {
      expect(line.startsWith("[galaxy-factory-tracing]")).toBe(true);
    }
    expect(lines[2]).toContain("boom");
  });

  it("mask is a passthrough until task 3.2 lands", () => {
    expect(mask("hello")).toBe("hello");
    expect(MASK_ERROR_SENTINEL).toBe("<fully masked due to failed mask function>");
  });

  it("parseHandoff returns null until task 3.3 lands", () => {
    expect(parseHandoff("FACTORY HANDOFF\nchange: x\nstage: build\n")).toBeNull();
  });

  it("truncation caps observations before masking", () => {
    const long = "a".repeat(20_000);
    const truncated = truncateForObservation(long, 8000);
    expect(truncated.length).toBeLessThanOrEqual(8000 + "…[truncated 12000 chars]…".length);
    expect(truncated).toContain("…[truncated 12000 chars]…");
    expect(truncateForObservation("short", 8000)).toBe("short");
  });

  it("observation cap is env-overridable", () => {
    expect(maxObservationChars()).toBe(8000);
  });
});
