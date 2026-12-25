import { describe, expect, it } from "vitest";

import {
  createRunTracer,
  type Observation,
  type ObservationFactory,
  type ObservationUpdate,
  truncateForObservation,
} from "../runs";

class FakeObservation implements Observation {
  readonly updates: ObservationUpdate[] = [];
  ended = false;
  endCount = 0;
  constructor(
    readonly kind: "segment" | "child",
    readonly name: string,
    readonly asType?: string,
    readonly parent?: FakeObservation,
  ) {}
  update(fields: ObservationUpdate): void {
    this.updates.push(fields);
  }
  end(): void {
    this.ended = true;
    this.endCount += 1;
  }
  get lastOutput(): unknown {
    for (let i = this.updates.length - 1; i >= 0; i -= 1) {
      if (this.updates[i]?.output !== undefined) return this.updates[i]?.output;
    }
    return undefined;
  }
}

class FakeTracer implements ObservationFactory {
  readonly segments: FakeObservation[] = [];
  readonly children: FakeObservation[] = [];
  readonly segmentParams: { name: string; traceId: string; tags: string[]; metadata: Record<string, unknown> }[] = [];

  openStageSegment(params: { name: string; traceId: string; tags: string[]; metadata: Record<string, unknown> }): Observation {
    const obs = new FakeObservation("segment", params.name);
    this.segments.push(obs);
    this.segmentParams.push(params);
    return obs;
  }
  openChild(parent: Observation, params: { name: string; asType: string; model?: string; input?: unknown; metadata?: Record<string, unknown> }): Observation {
    const obs = new FakeObservation("child", params.name, params.asType, parent as FakeObservation);
    this.children.push(obs);
    return obs;
  }
  childrenNamed(name: string): FakeObservation[] {
    return this.children.filter((c) => c.name === name);
  }
}

function makeTracer(tracer = new FakeTracer(), environment = "dev") {
  const createTraceId = async (seed: string) => `trace-${seed}`;
  const run = createRunTracer({ tracer, createTraceId, environment, maxObservationChars: 8000 });
  return { run, tracer, createTraceId };
}

const HANDOFF = (change: string, stage: string, role: string) =>
  `FACTORY HANDOFF\nchange: ${change}\nstage: ${stage}\nrole: ${role}\n`;

describe("truncateForObservation (TM-LF-02 size cap)", () => {
  it("caps a 20 000-char value with the truncation marker", () => {
    const long = "a".repeat(20_000);
    const out = truncateForObservation(long, 8000);
    expect(out).toContain("…[truncated 12000 chars]…");
    expect(out.startsWith("a".repeat(8000))).toBe(true);
  });
  it("stringifies non-string values before capping", () => {
    const out = truncateForObservation({ command: "x".repeat(9000) }, 8000);
    expect(out).toContain("…[truncated");
  });
});

describe("stage-segment traces", () => {
  it("opens one segment per (change, stage) with a deterministic trace id", async () => {
    const { run, tracer, createTraceId } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    await run.onChildSessionCreated({ sessionID: "s2", parentID: "root", handoffText: HANDOFF("add-x", "test", "test-engineer") });

    expect(tracer.segments).toHaveLength(2);
    expect(tracer.segmentParams[0]?.name).toBe("factory-stage:add-x:build");
    expect(tracer.segmentParams[0]?.traceId).toBe(await createTraceId("galaxy-factory:add-x:build"));
    expect(tracer.segmentParams[1]?.name).toBe("factory-stage:add-x:test");
    expect(tracer.segmentParams[1]?.traceId).toBe(await createTraceId("galaxy-factory:add-x:test"));
  });

  it("sets the factory tags and metadata on the segment root", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    const tags = tracer.segmentParams[0]?.tags ?? [];
    expect(tags).toContain("source=factory");
    expect(tags).toContain("change=add-x");
    expect(tags).toContain("stage=build");
    expect(tags).toContain("environment=dev");
    expect(tracer.segmentParams[0]?.metadata).toMatchObject({ change: "add-x", stage: "build" });
  });

  it("reuses the segment for a second dispatch in the same (change, stage)", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    await run.onChildSessionCreated({ sessionID: "s2", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    expect(tracer.segments).toHaveLength(1);
  });
});

describe("subagent agent observations", () => {
  it("names the agent observation by role and nests it under the segment root", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    const agents = tracer.childrenNamed("backend-developer");
    expect(agents).toHaveLength(1);
    expect(agents[0]?.asType).toBe("agent");
    expect(agents[0]?.parent).toBe(tracer.segments[0]);
  });

  it("suffixes a repeat dispatch of the same role with #2, #3", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    await run.onChildSessionCreated({ sessionID: "s2", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    await run.onChildSessionCreated({ sessionID: "s3", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    expect(tracer.childrenNamed("backend-developer")).toHaveLength(1);
    expect(tracer.childrenNamed("backend-developer#2")).toHaveLength(1);
    expect(tracer.childrenNamed("backend-developer#3")).toHaveLength(1);
  });

  it("ends the agent observation on session.idle with the handoff summary as output", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    const agent = tracer.childrenNamed("backend-developer")[0]!;
    run.onSessionEnd({ sessionID: "s1", reason: "idle", output: "FACTORY HANDOFF\nstatus: PASS\nsummary: group 1 done\n" });
    expect(agent.ended).toBe(true);
    expect(agent.lastOutput).toBe("group 1 done");
  });

  it("ends the agent observation on session.error and session.deleted", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "r1") });
    await run.onChildSessionCreated({ sessionID: "s2", parentID: "root", handoffText: HANDOFF("add-x", "build", "r2") });
    run.onSessionEnd({ sessionID: "s1", reason: "error" });
    run.onSessionEnd({ sessionID: "s2", reason: "deleted" });
    expect(tracer.childrenNamed("r1")[0]?.ended).toBe(true);
    expect(tracer.childrenNamed("r2")[0]?.ended).toBe(true);
  });

  it("does not trace a child session with no parseable handoff", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: "just a normal prompt" });
    expect(tracer.segments).toHaveLength(0);
    expect(tracer.children).toHaveLength(0);
  });

  it("falls back to the recorded task-dispatch handoff when the first message is unreadable", async () => {
    const { run, tracer } = makeTracer();
    run.onTaskDispatch({ parentID: "root", callID: "dispatch", input: { prompt: HANDOFF("add-x", "build", "backend-developer") } });
    // readFirstMessage fails (returns null) → fallback to the recorded handoff.
    const readTracer = new FakeTracer();
    const run2 = createRunTracer({
      tracer: readTracer,
      createTraceId: async (seed) => `trace-${seed}`,
      environment: "dev",
      readFirstMessage: async () => null,
    });
    run2.onTaskDispatch({ parentID: "root", callID: "dispatch", input: { prompt: HANDOFF("add-x", "build", "backend-developer") } });
    await run2.onChildSessionCreated({ sessionID: "s1", parentID: "root" });
    expect(readTracer.childrenNamed("backend-developer")).toHaveLength(1);
    expect(tracer.segments).toHaveLength(0); // the first run was never fed a session
  });
});

describe("background subagents (opencode 2.6.7: the dispatch returns while the subagent runs)", () => {
  const parentID = "root";
  const dispatch = (run: ReturnType<typeof makeTracer>["run"], callID: string, prompt: string) =>
    run.onTaskDispatch({ parentID, callID, input: { prompt } });
  const returned = (run: ReturnType<typeof makeTracer>["run"], callID: string, childSessionID: string) =>
    run.onToolAfter({ sessionID: parentID, callID, status: "completed", childSessionID });

  it("links parallel siblings exactly, whichever of the event and the result comes first", async () => {
    const { run, tracer } = makeTracer();
    dispatch(run, "a", HANDOFF("add-x", "test", "tester"));
    dispatch(run, "b", HANDOFF("add-y", "build", "dev"));
    dispatch(run, "c", HANDOFF("add-y", "docs", "writer"));
    await run.onChildSessionCreated({ sessionID: "s-b", parentID });
    await returned(run, "c", "s-c");
    await Promise.all([returned(run, "a", "s-a"), run.onChildSessionCreated({ sessionID: "s-a", parentID })]);
    await returned(run, "b", "s-b");
    await run.onChildSessionCreated({ sessionID: "s-c", parentID });
    expect(tracer.children.map((c) => [c.name, c.parent?.name]).sort()).toEqual([
      ["dev", "factory-stage:add-y:build"],
      ["tester", "factory-stage:add-x:test"],
      ["writer", "factory-stage:add-y:docs"],
    ]);
  });

  it("keeps a first model call that starts before the dispatch returns, and forgets finished ones", async () => {
    const { run, tracer } = makeTracer();
    dispatch(run, "a", HANDOFF("add-x", "build", "dev"));
    run.onModelCallStart({ sessionID: "s1", model: "m" });
    await returned(run, "a", "s1");
    expect(tracer.childrenNamed("dev:model-call")).toHaveLength(1);
    run.onModelCallEnd({ sessionID: "s1", kind: "primary" });
    expect(tracer.childrenNamed("dev:model-call")[0]?.ended).toBe(true);
    dispatch(run, "b", HANDOFF("add-x", "build", "dev"));
    run.onModelCallStart({ sessionID: "s2" });
    run.onModelCallEnd({ sessionID: "s2", kind: "primary" });
    await returned(run, "b", "s2");
    expect(tracer.children.filter((c) => c.asType === "generation")).toHaveLength(1);
  });

  it("opens a new observation when a finished session is resumed, with or without a new handoff", async () => {
    const { run, tracer } = makeTracer();
    for (const [callID, prompt] of [["a", HANDOFF("add-x", "build", "dev")], ["b", "Return the corrected report."], ["c", HANDOFF("add-x", "test", "dev")]] as const) {
      dispatch(run, callID, prompt);
      await returned(run, callID, "s1");
      run.onSessionEnd({ sessionID: "s1", reason: "idle" });
    }
    expect(tracer.children.map((c) => [c.name, c.parent?.name, c.endCount])).toEqual([
      ["dev", "factory-stage:add-x:build", 1],
      ["dev#2", "factory-stage:add-x:build", 1],
      ["dev", "factory-stage:add-x:test", 1],
    ]);
  });

  it("does not trace a background subagent without a handoff", async () => {
    const { run, tracer } = makeTracer();
    dispatch(run, "a", "just a normal prompt");
    await returned(run, "a", "s1");
    expect(tracer.children).toHaveLength(0);
  });
});

describe("tool observations", () => {
  it("nests a tool observation under the session's agent observation, paired by call id", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    const agent = tracer.childrenNamed("backend-developer")[0]!;
    run.onToolBefore({ sessionID: "s1", callID: "call-1", tool: "bash", input: { command: "ls" } });
    run.onToolAfter({ sessionID: "s1", callID: "call-1", status: "completed", result: { content: "ok" } });
    const tools = tracer.childrenNamed("bash");
    expect(tools).toHaveLength(1);
    expect(tools[0]?.asType).toBe("tool");
    expect(tools[0]?.parent).toBe(agent);
    expect(tools[0]?.ended).toBe(true);
    expect(tools[0]?.lastOutput).toBe(JSON.stringify({ content: "ok" }));
  });

  it("truncates a 20 000-char tool result with the marker before it is set", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "r") });
    run.onToolBefore({ sessionID: "s1", callID: "c1", tool: "read", input: {} });
    run.onToolAfter({ sessionID: "s1", callID: "c1", status: "completed", result: "x".repeat(20_000) });
    const tool = tracer.childrenNamed("read")[0]!;
    const output = tool.lastOutput as string;
    expect(output).toContain("…[truncated 12000 chars]…");
    expect(output.length).toBeLessThanOrEqual(8000 + "…[truncated 12000 chars]…".length);
  });

  it("records an error result on a failed tool call", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "r") });
    run.onToolBefore({ sessionID: "s1", callID: "c1", tool: "bash", input: {} });
    run.onToolAfter({ sessionID: "s1", callID: "c1", status: "error", error: { message: "boom" } });
    const tool = tracer.childrenNamed("bash")[0]!;
    expect(tool.lastOutput).toBe(JSON.stringify({ message: "boom" }));
  });

  it("nests a factory-root-session tool call under a factory agent observation", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "r") });
    run.onToolBefore({ sessionID: "unrelated", callID: "c1", tool: "task", input: {} });
    expect(tracer.childrenNamed("factory")).toHaveLength(0);
    run.onToolBefore({ sessionID: "root", callID: "c1", tool: "task", input: {} });
    const factoryAgents = tracer.childrenNamed("factory");
    expect(factoryAgents).toHaveLength(1);
    expect(factoryAgents[0]?.asType).toBe("agent");
    const tools = tracer.childrenNamed("task");
    expect(tools[0]?.parent).toBe(factoryAgents[0]);
  });
});

describe("generation observations", () => {
  it("pairs context-start with the primary http.response end (FIFO)", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "backend-developer") });
    const agent = tracer.childrenNamed("backend-developer")[0]!;
    run.onModelCallStart({ sessionID: "s1", model: "claude-x" });
    run.onModelCallEnd({ sessionID: "s1", kind: "primary" });
    const gens = tracer.childrenNamed("backend-developer:model-call");
    expect(gens).toHaveLength(1);
    expect(gens[0]?.asType).toBe("generation");
    expect(gens[0]?.parent).toBe(agent);
    expect(gens[0]?.ended).toBe(true);
  });

  it("ignores non-primary http.response (title/compaction do not end a generation)", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "r") });
    run.onModelCallStart({ sessionID: "s1" });
    run.onModelCallEnd({ sessionID: "s1", kind: "title" });
    const gen = tracer.childrenNamed("r:model-call")[0]!;
    expect(gen.ended).toBe(false);
  });

  it("attaches best-effort usage metadata to the latest generation", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "r") });
    run.onModelCallStart({ sessionID: "s1" });
    run.onUsage({ sessionID: "s1", tokens: { input: 10, output: 5 }, cost: 0.001 });
    const gen = tracer.childrenNamed("r:model-call")[0]!;
    expect(gen.updates.some((u) => u.metadata !== undefined)).toBe(true);
  });

  it("ends dangling generations on session end", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "r") });
    run.onModelCallStart({ sessionID: "s1" }); // never paired with an http.response
    run.onSessionEnd({ sessionID: "s1", reason: "idle" });
    expect(tracer.childrenNamed("r:model-call")[0]?.ended).toBe(true);
  });
});

describe("shutdown", () => {
  it("ends every open observation and is idempotent", async () => {
    const { run, tracer } = makeTracer();
    await run.onChildSessionCreated({ sessionID: "s1", parentID: "root", handoffText: HANDOFF("add-x", "build", "r") });
    run.onToolBefore({ sessionID: "s1", callID: "c1", tool: "bash", input: {} });
    await run.shutdown();
    expect(tracer.segments[0]?.ended).toBe(true);
    expect(tracer.childrenNamed("r")[0]?.ended).toBe(true);
    expect(tracer.childrenNamed("bash")[0]?.ended).toBe(true);
    await run.shutdown(); // idempotent — no throw, no double-end
    expect(tracer.segments[0]?.endCount).toBe(1);
  });
});
