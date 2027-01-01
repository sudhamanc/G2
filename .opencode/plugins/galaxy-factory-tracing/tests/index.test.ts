/**
 * Task 5.1 (test-engineer): index.ts wiring tests.
 *
 * Exercises the real plugin entry (`setup`) against a fake opencode Context
 * with every Langfuse/OTel/AWS dependency mocked via `vi.doMock` — no
 * network, no AWS, no real SDK. Covers the design › Disable precedence,
 * the fail-open self-disable paths (dependency import failure, credential
 * failure, SDK init failure, hook registration failure, event/hook handler
 * throws), the pinned event subset, the TM-LF-01 mask wiring into
 * LangfuseSpanProcessor, and cleanup.
 *
 * Spec scenarios proven here (factory-observability):
 *   - "Disabled configuration produces no traces" (env switch + plugin option)
 *   - "Unresolvable credentials disable tracing" (plugin side, wiring level)
 *   - "Platform unreachable during a factory run" (fail-open: no failure
 *     escapes setup or a handler; failures are recorded in the local log)
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const CHANGE = "add-langfuse-observability";
const HANDOFF = `FACTORY HANDOFF\nchange: ${CHANGE}\nstage: build\nrole: backend-developer\n`;

const CREDS = {
  publicKey: "pk-lf-test",
  secretKey: "sk-lf-test",
  baseUrl: "https://us.cloud.langfuse.com",
};

/** The pinned subscribable subset (index.ts › SUBSCRIBED_EVENT_TYPES). */
const PINNED_TYPES = [
  "session.created",
  "session.idle",
  "session.execution.succeeded",
  "session.execution.failed",
  "session.execution.interrupted",
  "session.deleted",
  "session.usage.updated",
];

type FakeEvent = { type: string; data?: Record<string, unknown> };

interface CtxState {
  toolHooks: Map<string, (event: unknown) => unknown>;
  sessionHooks: Map<string, (event: unknown) => unknown>;
  disposeCount: number;
  subscribeArgs: { types: readonly string[] }[];
  /** Queue an event into the live subscription after setup (test control). */
  pushEvent: (event: FakeEvent) => void;
}

function makeCtx(options: {
  pluginOptions?: Record<string, unknown>;
  messages?: Record<string, { type: string; text: string }[]>;
  events?: FakeEvent[];
  hookRegistrationFails?: boolean;
} = {}) {
  const state: CtxState = {
    toolHooks: new Map(),
    sessionHooks: new Map(),
    disposeCount: 0,
    subscribeArgs: [],
    pushEvent: () => {},
  };
  const messages = options.messages ?? {};
  const events = [...(options.events ?? [])];
  // Events pushed after setup (e.g. a child session created after a task
  // dispatch was recorded through the execute.before hook).
  const pending: FakeEvent[] = [];
  let wake: (() => void) | null = null;
  state.pushEvent = (event: FakeEvent) => {
    pending.push(event);
    if (wake) {
      const notify = wake;
      wake = null;
      notify();
    }
  };
  const ctx = {
    options: options.pluginOptions ?? {},
    tool: {
      hook: async (name: string, fn: (event: unknown) => unknown) => {
        if (options.hookRegistrationFails) throw new Error("hook registration unavailable");
        state.toolHooks.set(name, fn);
        return { dispose: async () => void (state.disposeCount += 1) };
      },
    },
    session: {
      hook: async (name: string, fn: (event: unknown) => unknown) => {
        if (options.hookRegistrationFails) throw new Error("hook registration unavailable");
        state.sessionHooks.set(name, fn);
        return { dispose: async () => void (state.disposeCount += 1) };
      },
      context: async (input: { sessionID: string }) => messages[input.sessionID] ?? [],
    },
    event: {
      subscribe: (input: { types: readonly string[]; signal: AbortSignal }) => {
        state.subscribeArgs.push({ types: input.types });
        const { signal } = input;
        return (async function* () {
          for (const event of events) yield event;
          // Stay open until aborted, like the real subscription, draining
          // any events pushed after setup.
          while (!signal.aborted) {
            if (pending.length > 0) {
              yield pending.shift()!;
              continue;
            }
            await new Promise<void>((resolve) => {
              wake = resolve;
              signal.addEventListener(
                "abort",
                () => {
                  wake = null;
                  resolve();
                },
                { once: true },
              );
            });
            wake = null;
          }
        })();
      },
    },
  };
  return { ctx, state };
}

/** Fake Langfuse observation handle (the LangfuseObsLike seam). */
function makeFakeObs() {
  const obs = {
    endCount: 0,
    updates: [] as Record<string, unknown>[],
    attributes: new Map<string, unknown>(),
    update(fields: Record<string, unknown>) {
      obs.updates.push(fields);
    },
    end() {
      obs.endCount += 1;
    },
    // Mirrors the real @opentelemetry/api Span shape (spanContext(), NOT
    // context() — m-0983 live-run finding).
    otelSpan: {
      spanContext: () => ({ traceId: "trace-parent", spanId: "span-parent", traceFlags: 1 }),
      setAttribute: (key: string, value: unknown) => obs.attributes.set(key, value),
    },
  };
  return obs;
}

interface DepsMocks {
  resolveCredentials: ReturnType<typeof vi.fn>;
  started: { name: string; attributes: unknown; options: unknown }[];
  spanProcessorParams: Record<string, unknown>[];
  sdk: { starts: number; flushes: number; startThrows: boolean };
  startObservation: ReturnType<typeof vi.fn>;
}

/** Mock all four dynamic-import dependency modules; returns the spies. */
function mockDeps(options: { credentials?: unknown; startThrows?: boolean } = {}): DepsMocks {
  const mocks: DepsMocks = {
    resolveCredentials: vi.fn(async () => (options.credentials === undefined ? CREDS : options.credentials)),
    started: [],
    spanProcessorParams: [],
    sdk: { starts: 0, flushes: 0, startThrows: options.startThrows === true },
    startObservation: vi.fn((name: string, attributes: unknown, opts: unknown) => {
      const obs = makeFakeObs();
      mocks.started.push({ name, attributes, options: opts });
      return obs;
    }),
  };
  vi.doMock("../credentials", () => ({ resolveCredentials: mocks.resolveCredentials }));
  vi.doMock("@langfuse/otel", () => ({
    LangfuseSpanProcessor: class {
      constructor(params: Record<string, unknown>) {
        mocks.spanProcessorParams.push(params);
      }
      async forceFlush() {
        mocks.sdk.flushes += 1;
      }
    },
  }));
  vi.doMock("@langfuse/tracing", () => ({
    startObservation: mocks.startObservation,
    createTraceId: async (seed?: string) => `trace-${seed}`,
    setLangfuseTracerProvider: () => {},
  }));
  vi.doMock("@opentelemetry/sdk-node", () => ({
    tracing: {
      BasicTracerProvider: class {
        constructor() {
          mocks.sdk.starts += 1;
          if (mocks.sdk.startThrows) throw new Error("SDK init failed");
        }
      },
    },
  }));
  return mocks;
}

async function loadPlugin() {
  vi.resetModules();
  delete (globalThis as Record<symbol, unknown>)[Symbol.for("galaxy-factory-tracing.own-provider-exporter")];
  const mod = await import("../index");
  return mod.default;
}

async function tick(ms = 10): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, ms));
}

let savedDisabled: string | undefined;
let savedEnv: string | undefined;
let consoleError: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  savedDisabled = process.env.GALAXY_FACTORY_TRACING_DISABLED;
  savedEnv = process.env.GALAXY_FACTORY_TRACING_ENV;
  delete process.env.GALAXY_FACTORY_TRACING_DISABLED;
  delete process.env.GALAXY_FACTORY_TRACING_ENV;
  consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  if (savedDisabled === undefined) delete process.env.GALAXY_FACTORY_TRACING_DISABLED;
  else process.env.GALAXY_FACTORY_TRACING_DISABLED = savedDisabled;
  if (savedEnv === undefined) delete process.env.GALAXY_FACTORY_TRACING_ENV;
  else process.env.GALAXY_FACTORY_TRACING_ENV = savedEnv;
  vi.restoreAllMocks();
  vi.doUnmock("../credentials");
  vi.doUnmock("@langfuse/otel");
  vi.doUnmock("@langfuse/tracing");
  vi.doUnmock("@opentelemetry/sdk-node");
});

describe("disable precedence (design › Disable; spec: Disabled configuration produces no traces)", () => {
  it("GALAXY_FACTORY_TRACING_DISABLED=1 → no-op, no credential work, no hooks, no subscription", async () => {
    process.env.GALAXY_FACTORY_TRACING_DISABLED = "1";
    const mocks = mockDeps();
    const { ctx, state } = makeCtx({ events: [{ type: "session.created", data: { sessionID: "s", parentID: "r" } }] });
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    expect(typeof cleanup).toBe("function");
    // The env switch is checked FIRST: zero dependency work of any kind.
    expect(mocks.resolveCredentials).not.toHaveBeenCalled();
    expect(mocks.sdk.starts).toBe(0);
    expect(state.toolHooks.size).toBe(0);
    expect(state.sessionHooks.size).toBe(0);
    expect(state.subscribeArgs).toHaveLength(0);
    expect(mocks.started).toHaveLength(0);
    await (cleanup as () => void)();
    // The disable decision is recorded locally; no credential/export activity.
    const logged = consoleError.mock.calls.map((call) => String(call[0])).join("\n");
    expect(logged).toContain("disabled via GALAXY_FACTORY_TRACING_DISABLED=1");
    expect(logged).not.toContain("credentials unavailable");
  });

  it("plugin option enabled=false → no-op, no credential work", async () => {
    const mocks = mockDeps();
    const { ctx, state } = makeCtx({ pluginOptions: { enabled: false } });
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    expect(typeof cleanup).toBe("function");
    expect(mocks.resolveCredentials).not.toHaveBeenCalled();
    expect(mocks.sdk.starts).toBe(0);
    expect(state.subscribeArgs).toHaveLength(0);
    await (cleanup as () => void)();
  });

  it("enabled=true (or absent) does NOT disable — tracing proceeds", async () => {
    const mocks = mockDeps();
    const { ctx } = makeCtx({ pluginOptions: { enabled: true } });
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    expect(mocks.resolveCredentials).toHaveBeenCalledTimes(1);
    expect(mocks.sdk.starts).toBe(1);
    await (cleanup as () => Promise<void>)();
  });
});

it("checkouts in one server share an exporter, and closing one keeps it running", async () => {
  const mocks = mockDeps();
  const plugin = await loadPlugin();
  const first = await plugin.setup(makeCtx().ctx as never);
  const second = await plugin.setup(makeCtx().ctx as never);
  expect(mocks.sdk.starts).toBe(1);
  await (first as () => Promise<void>)();
  await (second as () => Promise<void>)();
  expect(mocks.sdk.flushes).toBe(2);
});

it("sends after a subagent ends, without waiting for cleanup", async () => {
  const mocks = mockDeps();
  const { ctx, state } = makeCtx();
  const plugin = await loadPlugin();
  const cleanup = await plugin.setup(ctx as never);
  state.pushEvent({ type: "session.execution.succeeded", data: { sessionID: "s" } });
  await tick();
  expect(mocks.sdk.flushes).toBe(1);
  await (cleanup as () => Promise<void>)();
});

describe("fail-open (design › Fail-open; spec: Platform unreachable during a factory run)", () => {
  it("dependency import failure → warning + self-disable; startup never breaks", async () => {
    vi.resetModules();
    vi.doMock("../credentials", () => ({ resolveCredentials: vi.fn() }));
    vi.doMock("@langfuse/otel", () => {
      throw new Error("Cannot find module '@langfuse/otel'");
    });
    const { ctx, state } = makeCtx();
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    expect(typeof cleanup).toBe("function"); // a no-op cleanup, not a throw
    expect(state.toolHooks.size).toBe(0);
    expect(state.subscribeArgs).toHaveLength(0);
    // The failure is recorded locally (fail-open contract).
    const logged = consoleError.mock.calls.map((call) => String(call[0])).join("\n");
    expect(logged).toContain("[galaxy-factory-tracing]");
    expect(logged).toContain("tracing dependencies unavailable");
    await (cleanup as () => void)();
  });

  it("unresolvable credentials → disabled for the session; factory unaffected", async () => {
    const mocks = mockDeps({ credentials: null });
    const { ctx, state } = makeCtx();
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    expect(typeof cleanup).toBe("function");
    expect(mocks.resolveCredentials).toHaveBeenCalledTimes(1);
    expect(mocks.sdk.starts).toBe(0);
    expect(state.toolHooks.size).toBe(0);
    expect(state.subscribeArgs).toHaveLength(0);
    await (cleanup as () => void)();
  });

  it("SDK init failure → warning + self-disable", async () => {
    const mocks = mockDeps({ startThrows: true });
    const { ctx, state } = makeCtx();
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    expect(typeof cleanup).toBe("function");
    expect(mocks.sdk.starts).toBe(1);
    expect(state.toolHooks.size).toBe(0);
    const logged = consoleError.mock.calls.map((call) => String(call[0])).join("\n");
    expect(logged).toContain("Langfuse SDK init failed");
    await (cleanup as () => void)();
  });

  it("hook registration failure degrades tracing but setup still returns a working cleanup", async () => {
    const mocks = mockDeps();
    const { ctx } = makeCtx({ hookRegistrationFails: true });
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    expect(typeof cleanup).toBe("function");
    expect(mocks.sdk.starts).toBe(1); // SDK up, hooks degraded
    const logged = consoleError.mock.calls.map((call) => String(call[0])).join("\n");
    expect(logged).toContain("hook registration failed");
    await (cleanup as () => Promise<void>)();
    expect(mocks.sdk.flushes).toBe(1);
  });

  it("a throwing event handler never escapes the event loop", async () => {
    const mocks = mockDeps();
    mocks.startObservation.mockImplementation(() => {
      throw new Error("export exploded");
    });
    const { ctx } = makeCtx({
      messages: { "ses-child": [{ type: "user", text: HANDOFF }] },
      events: [{ type: "session.created", data: { sessionID: "ses-child", parentID: "ses-root" } }],
    });
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    await tick(); // the event handler runs and swallows the throw
    const logged = consoleError.mock.calls.map((call) => String(call[0])).join("\n");
    expect(logged).toContain("event handler error");
    await (cleanup as () => Promise<void>)();
  });

  it("a throwing hook body is swallowed by the guard (factory unaffected)", async () => {
    const mocks = mockDeps();
    const { ctx, state } = makeCtx({
      messages: { "ses-child": [{ type: "user", text: HANDOFF }] },
      events: [{ type: "session.created", data: { sessionID: "ses-child", parentID: "ses-root" } }],
    });
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    await tick(); // child session traced successfully first
    expect(mocks.started.length).toBeGreaterThanOrEqual(2);

    // Now make exports explode: the hook guard must swallow the throw.
    mocks.startObservation.mockImplementation(() => {
      throw new Error("export exploded");
    });
    const before = state.toolHooks.get("execute.before");
    expect(before).toBeDefined();
    await expect(
      before?.({ sessionID: "ses-child", id: "call-1", tool: "bash", input: { command: "ls" } }),
    ).resolves.toBeUndefined();
    const logged = consoleError.mock.calls.map((call) => String(call[0])).join("\n");
    expect(logged).toContain("hook error");
    await (cleanup as () => Promise<void>)();
  });
});

describe("wiring (task 3.5; spec: A factory run with two subagents produces one tagged trace)", () => {
  it("happy path: hooks registered, pinned subset subscribed, child session traced, cleanup disposes", async () => {
    const mocks = mockDeps();
    const { ctx, state } = makeCtx({
      messages: { "ses-child": [{ type: "user", text: HANDOFF }] },
      events: [
        { type: "session.created", data: { sessionID: "ses-child", parentID: "ses-root" } },
      ],
    });
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    await tick();

    // The pinned event subset is subscribed exactly (build-time verification record).
    expect(state.subscribeArgs).toHaveLength(1);
    expect(state.subscribeArgs[0]?.types).toEqual(PINNED_TYPES);

    // Hooks registered: two tool hooks + two session hooks.
    expect([...state.toolHooks.keys()].sort()).toEqual(["execute.after", "execute.before"]);
    expect([...state.sessionHooks.keys()].sort()).toEqual(["context", "http.response"]);

    // Segment root opened with the deterministic trace id and factory tags.
    const segment = mocks.started[0];
    expect(segment?.name).toBe(`factory-stage:${CHANGE}:build`);
    const segmentObs = mocks.startObservation.mock.results[0]?.value as ReturnType<typeof makeFakeObs>;
    expect(segmentObs.attributes.get("langfuse.trace.tags")).toEqual([
      "source=factory",
      `change=${CHANGE}`,
      "stage=build",
      "environment=dev",
      "project=galaxy-2-0",
    ]);
    const segmentOptions = segment?.options as { asType: string; parentSpanContext: { traceId: string } };
    expect(segmentOptions.asType).toBe("span");
    expect(segmentOptions.parentSpanContext.traceId).toBe(`trace-galaxy-factory:${CHANGE}:build`);

    // Subagent agent observation named by handoff role, nested under the segment.
    const child = mocks.started[1];
    expect(child?.name).toBe("backend-developer");
    const childOptions = child?.options as { asType: string; parentSpanContext: { traceId: string } };
    expect(childOptions.asType).toBe("agent");
    // Tool call through the registered hook: nested tool observation, paired by call id.
    await state.toolHooks.get("execute.before")?.({
      sessionID: "ses-child",
      id: "call-1",
      tool: "bash",
      input: { command: "ls" },
    });
    await state.toolHooks.get("execute.after")?.({
      sessionID: "ses-child",
      id: "call-1",
      status: "completed",
      result: "ok",
    });
    const tool = mocks.started.find((s) => (s.options as { asType?: string }).asType === "tool");
    expect(tool?.name).toBe("bash");

    // session.idle ends the agent observation (handoff summary as output).
    state.pushEvent({ type: "session.idle", data: { sessionID: "ses-child" } });
    await tick();
    const childObs = mocks.startObservation.mock.results[1]?.value as ReturnType<typeof makeFakeObs>;
    expect(childObs.endCount).toBe(1);
    expect(childObs.updates.some((u) => u.output !== undefined)).toBe(true);

    // Cleanup disposes every registration and shuts the SDK down.
    await (cleanup as () => Promise<void>)();
    expect(state.disposeCount).toBe(4);
    expect(mocks.sdk.flushes).toBe(2); // once when the subagent ended, once at cleanup
  });

  it("TM-LF-01: the mask callback is wired into LangfuseSpanProcessor and masks secrets", async () => {
    const mocks = mockDeps();
    const { ctx } = makeCtx();
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);

    expect(mocks.spanProcessorParams).toHaveLength(1);
    const params = mocks.spanProcessorParams[0] ?? {};
    // Credentials passed explicitly (never via LANGFUSE_* env).
    expect(params.publicKey).toBe(CREDS.publicKey);
    expect(params.secretKey).toBe(CREDS.secretKey);
    expect(params.baseUrl).toBe(CREDS.baseUrl);
    expect(params.environment).toBe("dev");
    const mask = params.mask as (arg: { data: unknown }) => unknown;
    expect(typeof mask).toBe("function");
    // The wired callback masks a secret value (real masking.ts, fail-closed).
    const masked = mask({ data: 'aws_access_key_id = "AKIAIOSFODNN7EXAMPLE"' });
    expect(String(masked)).not.toContain("AKIAIOSFODNN7EXAMPLE");
    expect(String(masked)).toContain("[REDACTED]");

    await (cleanup as () => Promise<void>)();
  });

  it("a non-child session (no parentID) is not traced", async () => {
    const mocks = mockDeps();
    const { ctx } = makeCtx({
      events: [{ type: "session.created", data: { sessionID: "ses-main" } }],
    });
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    await tick();
    expect(mocks.started).toHaveLength(0);
    await (cleanup as () => Promise<void>)();
  });

  it("SEC-LF-02 / RC-1: the task-tool handoff fallback fires through the real wiring when the context read fails", async () => {
    const mocks = mockDeps();
    // No messages for any session: readFirstMessage always fails (empty
    // context), so the ONLY handoff source is the recorded task dispatch.
    const { ctx, state } = makeCtx();
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    await tick();

    // The factory dispatches a subagent via the task tool; the handoff
    // text is the task prompt. execute.before records it (onTaskDispatch).
    await state.toolHooks.get("execute.before")?.({
      sessionID: "ses-root",
      id: "call-task",
      tool: "task",
      input: { prompt: HANDOFF },
    });

    // The child session is created afterwards; its first-message read
    // fails → resolveHandoff falls back to the recorded dispatch.
    state.pushEvent({ type: "session.created", data: { sessionID: "ses-child", parentID: "ses-root" } });
    await tick();

    // Traced via the fallback: the segment root AND the role-named agent
    // observation exist (without the wiring, started would be empty).
    const segment = mocks.started.find((s) => s.name === `factory-stage:${CHANGE}:build`);
    expect(segment).toBeDefined();
    const child = mocks.started.find(
      (s) => (s.options as { asType?: string }).asType === "agent" && s.name === "backend-developer",
    );
    expect(child).toBeDefined();

    await (cleanup as () => Promise<void>)();
  });
});
describe("m-0985: opencode 2.4.5 real shapes (subagent tool name + preambled first message)", () => {
  it("the subagent tool (opencode 2.4.5's dispatch name) records the handoff fallback", async () => {
    const mocks = mockDeps();
    // No messages for any session: the ONLY handoff source is the recorded
    // dispatch — the fallback path that was dead while gated on `task`.
    const { ctx, state } = makeCtx();
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    await tick();

    await state.toolHooks.get("execute.before")?.({
      sessionID: "ses-root",
      id: "call-subagent",
      tool: "subagent",
      input: { prompt: HANDOFF },
    });
    state.pushEvent({ type: "session.created", data: { sessionID: "ses-child", parentID: "ses-root" } });
    await tick();

    const segment = mocks.started.find((s) => s.name === `factory-stage:${CHANGE}:build`);
    expect(segment).toBeDefined();
    const child = mocks.started.find(
      (s) => (s.options as { asType?: string }).asType === "agent" && s.name === "backend-developer",
    );
    expect(child).toBeDefined();

    await (cleanup as () => Promise<void>)();
  });

  it("a child first message carrying the opencode subagent preamble still traces", async () => {
    const mocks = mockDeps();
    // The real shape: opencode prepends the known preamble to the child's
    // first user message (m-0985 root cause 2).
    const preambled = `You are a subagent spawned by another session.\n${HANDOFF}`;
    const { ctx } = makeCtx({
      messages: { "ses-child": [{ type: "user", text: preambled }] },
      events: [
        { type: "session.created", data: { sessionID: "ses-child", parentID: "ses-root" } },
        { type: "session.idle", data: { sessionID: "ses-child" } },
      ],
    });
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    await tick();

    const segment = mocks.started.find((s) => s.name === `factory-stage:${CHANGE}:build`);
    expect(segment).toBeDefined();
    const child = mocks.started.find(
      (s) => (s.options as { asType?: string }).asType === "agent" && s.name === "backend-developer",
    );
    expect(child).toBeDefined();
    const childObs = mocks.startObservation.mock.results[1]?.value as ReturnType<typeof makeFakeObs>;
    expect(childObs.endCount).toBe(1); // ended on session.idle

    await (cleanup as () => Promise<void>)();
  });
});

// m-0985: pin the REAL opencode 2.4.5 shapes. The suite's earlier fixtures
// used the `task` tool name and unpreambled first messages — the
// test-environment divergence that let the defect through (the vitest
// suite was green while every real dispatch went untraced).
describe("m-0985: opencode 2.4.5 real shapes — subagent tool name + preambled first message", () => {
  it("the subagent-tool dispatch (opencode 2.4.5's real dispatch tool) fires the handoff fallback", async () => {
    const mocks = mockDeps();
    // No messages for any session: readFirstMessage always fails (empty
    // context), so the ONLY handoff source is the recorded dispatch.
    const { ctx, state } = makeCtx();
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    await tick();

    // opencode 2.4.5 names the subagent-dispatch tool `subagent` (not
    // `task`): execute.before records its input (onTaskDispatch).
    await state.toolHooks.get("execute.before")?.({
      sessionID: "ses-root",
      id: "call-subagent",
      tool: "subagent",
      input: { prompt: HANDOFF },
    });

    // The child session is created afterwards; its first-message read
    // fails → resolveHandoff falls back to the recorded dispatch.
    state.pushEvent({ type: "session.created", data: { sessionID: "ses-child", parentID: "ses-root" } });
    await tick();

    // Traced via the fallback: the segment root AND the role-named agent
    // observation exist (with the old `task`-only gate, started is empty).
    const segment = mocks.started.find((s) => s.name === `factory-stage:${CHANGE}:build`);
    expect(segment).toBeDefined();
    const child = mocks.started.find(
      (s) => (s.options as { asType?: string }).asType === "agent" && s.name === "backend-developer",
    );
    expect(child).toBeDefined();

    await (cleanup as () => Promise<void>)();
  });

  it("a non-dispatch tool does not record the handoff fallback (the gate discriminates)", async () => {
    const mocks = mockDeps();
    const { ctx, state } = makeCtx();
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    await tick();

    // A handoff-shaped prompt riding an unrelated tool must NOT be recorded
    // as a dispatch handoff (the gate matches only the dispatch tool names).
    await state.toolHooks.get("execute.before")?.({
      sessionID: "ses-root",
      id: "call-bash",
      tool: "bash",
      input: { prompt: HANDOFF },
    });

    state.pushEvent({ type: "session.created", data: { sessionID: "ses-child", parentID: "ses-root" } });
    await tick();

    // No handoff source → the child is not traced (fail-safe, per runs.ts).
    expect(mocks.started).toHaveLength(0);
    const logged = consoleError.mock.calls.map((call) => String(call[0])).join("\n");
    expect(logged).toContain("no parseable FACTORY HANDOFF");

    await (cleanup as () => Promise<void>)();
  });

  it("a preambled child first message parses through the primary path (the real first-message shape)", async () => {
    const mocks = mockDeps();
    // opencode 2.4.5 prepends the subagent preamble to the child's first
    // user message; parseHandoff must locate the block after it.
    const preambled = `You are a subagent spawned by another session.\n${HANDOFF}`;
    const { ctx } = makeCtx({
      messages: { "ses-child": [{ type: "user", text: preambled }] },
      events: [{ type: "session.created", data: { sessionID: "ses-child", parentID: "ses-root" } }],
    });
    const plugin = await loadPlugin();
    const cleanup = await plugin.setup(ctx as never);
    await tick();

    // Traced through the PRIMARY path — no dispatch fallback was recorded.
    const segment = mocks.started.find((s) => s.name === `factory-stage:${CHANGE}:build`);
    expect(segment).toBeDefined();
    const child = mocks.started.find(
      (s) => (s.options as { asType?: string }).asType === "agent" && s.name === "backend-developer",
    );
    expect(child).toBeDefined();

    await (cleanup as () => Promise<void>)();
  });
});

describe("opencode 2.6.7 real shapes: background subagents", () => {
  const start = async (status: string) => {
    const mocks = mockDeps();
    // The child's messages are not readable when it is created; its last one is an assistant message.
    const messages: Record<string, { type: string; text: string }[]> = {};
    const { ctx, state } = makeCtx({ messages });
    const cleanup = await (await loadPlugin()).setup(ctx as never);
    const call = { sessionID: "ses-root", id: "call-1", tool: "subagent" };
    await state.toolHooks.get("execute.before")?.({ ...call, input: { agent: "dev", description: "d", prompt: HANDOFF } });
    await state.toolHooks.get("execute.after")?.({
      ...call,
      status: "completed",
      result: { output: { sessionID: "ses-child", status, output: "The subagent is working in the background" } },
    });
    return { mocks, state, cleanup, messages };
  };

  it("traces the session named by a running dispatch and ends it on execution.succeeded", async () => {
    const { mocks, state, cleanup, messages } = await start("running");
    state.pushEvent({ type: "session.created", data: { sessionID: "ses-child", parentID: "ses-root" } });
    await tick();
    expect(mocks.started.map((s) => s.name)).toEqual([`factory-stage:${CHANGE}:build`, "backend-developer"]);
    const child = mocks.startObservation.mock.results[1]?.value as ReturnType<typeof makeFakeObs>;
    messages["ses-child"] = [{ type: "assistant", content: [{ type: "text", text: "summary: all done" }] } as never];
    state.pushEvent({ type: "session.execution.succeeded", data: { sessionID: "ses-child" } });
    await tick();
    expect(child.endCount).toBe(1);
    expect(child.updates.at(-1)).toEqual({ output: "all done" });
    await cleanup?.();
  });

  it("does not reopen the session of a dispatch that already finished", async () => {
    const { mocks, cleanup } = await start("completed");
    expect(mocks.started).toHaveLength(0);
    await cleanup?.();
  });
});
