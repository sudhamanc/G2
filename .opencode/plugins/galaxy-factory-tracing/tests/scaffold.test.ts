import { describe, expect, it } from "vitest";

import { logError, logInfo, logWarn } from "../log";

describe("log helpers", () => {
  it("emit the [galaxy-factory-tracing] prefix to console.error", () => {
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
    expect(lines[0]).toContain("info");
    expect(lines[1]).toContain("WARNING");
    expect(lines[2]).toContain("ERROR");
    expect(lines[2]).toContain("boom");
  });

  it("logError reduces a non-Error throw to a string without raising", () => {
    const lines: string[] = [];
    const original = console.error;
    console.error = (line: string) => {
      lines.push(line);
    };
    try {
      logError("failure", "string failure");
    } finally {
      console.error = original;
    }
    expect(lines[0]).toContain("string failure");
  });
});
