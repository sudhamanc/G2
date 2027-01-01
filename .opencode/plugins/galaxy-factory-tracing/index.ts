/**
 * galaxy-factory-tracing — opencode plugin entry point (task 3.5).
 *
 * Emits Langfuse traces for factory runs: one tagged trace per
 * (change, stage) segment, subagent agent observations named by handoff
 * role, tool and model-call observations nested under them.
 *
 * Fail-open contract (design › Factory plugin): a broken plugin directory
 * can never break opencode startup. Every Langfuse/OTel/AWS import is
 * dynamic inside `setup` under try/catch; missing dependencies or init
 * failure degrade to a warning + self-disable. Every hook body and event
 * handler is wrapped in try/catch — EXCEPT the mask callback, which is
 * fail-closed (masking.ts) and is wired directly into LangfuseSpanProcessor
 * with no surrounding try/catch (TM-LF-01).
 *
 * Build-time event-subset verification (design › Hook surface, resolved
 * against the opencode v2.4.5 / @opencode/client 2.4.5 types, rechecked with 2.6.7 —
 * the V2EventEncoded schema the design names as the build-time authority):
 * the V2 event union has NO `session.error` and NO `message.part.updated`
 * (both are V1-schema names). The working subset pinned here is therefore
 *   session.created          (child-session detection via parentID)
 *   session.execution.succeeded   (subagent round done → end its agent observation)
 *   session.execution.failed      (subagent errored → end its agent observation)
 *   session.execution.interrupted (subagent stopped → end its agent observation)
 *   session.idle                  (in the union, but 2.6.7 sends execution.succeeded instead)
 *   session.deleted               (subagent removed → end its agent observation)
 *   session.usage.updated         (best-effort token metadata)
 * `session.usage.recorded` is a durable event NOT in the subscribable
 * V2Event union (only session.usage.updated is), so it is excluded.
 * Over-subscribing is safe (unknown type names are ignored with a server-log
 * warning), but the subset is pinned to what actually fires in V2.
 */
import { Plugin } from "@opencode/plugin";

import { depsModule, recordState } from "./install.ts";
import { logError, logInfo, logWarn } from "./log.ts";

const PLUGIN_ID = "galaxy-factory-tracing";

/**
 * The span processor every checkout in this process shares. Renamed when the
 * exporter moved to its own tracer provider: a server that loaded an older
 * plugin still holds the old one, which receives nothing.
 */
const EXPORTER = Symbol.for("galaxy-factory-tracing.own-provider-exporter");
interface Exporter {
  forceFlush(): Promise<void>;
}

/** Structural view of an OTel span context (the deterministic-trace-id seam). */
interface SpanContextLike {
  traceId: string;
  spanId: string;
  traceFlags: number;
}

/**
 * Structural view of the OTel span behind a Langfuse observation.
 *
 * Pinned against the installed @opentelemetry/api 1.9.1 `Span` interface
 * (build/src/trace/span.d.ts): the span-context accessor is
 * `spanContext(): SpanContext` — there is NO `context()` method (m-0983
 * live-run finding: calling `context()` threw `is not a function` and
 * broke every child observation).
 */
interface OtelSpanLike {
  spanContext(): SpanContextLike;
  setAttribute(key: string, value: string | readonly string[]): void;
}

/** Structural view of a Langfuse observation (span/agent/tool/generation). */
interface LangfuseObsLike {
  update(attributes: Record<string, unknown>): unknown;
  end(): void;
  readonly otelSpan: OtelSpanLike;
}

/**
 * The subset of opencode event types this plugin acts on (pinned above).
 * Kept as plain strings so the subscribe call does not depend on the
 * generated event union at compile time.
 */
const SUBSCRIBED_EVENT_TYPES = [
  "session.created",
  "session.idle",
  "session.execution.succeeded",
  "session.execution.failed",
  "session.execution.interrupted",
  "session.deleted",
  "session.usage.updated",
] as const;

/** Events after which a subagent's trace is complete. */
const ENDED: ReadonlySet<string> = new Set([
  "session.idle",
  "session.execution.succeeded",
  "session.execution.failed",
  "session.execution.interrupted",
]);

/** The documented pattern for a predetermined trace id (Langfuse docs). */
const PLACEHOLDER_PARENT_SPAN_ID = "0123456789abcdef";

export default Plugin.define({
  id: PLUGIN_ID,
  async setup(ctx) {
    // ---- Disable precedence (design › Disable) -------------------------------
    // 1. env switch, checked first (before any credential work)
    if (process.env.GALAXY_FACTORY_TRACING_DISABLED === "1") {
      logInfo("disabled via GALAXY_FACTORY_TRACING_DISABLED=1; emitting nothing");
      recordState(false, "switched off with GALAXY_FACTORY_TRACING_DISABLED=1");
      return () => {};
    }
    // 2. plugin option (object form in opencode.jsonc)
    if ((ctx.options as { enabled?: unknown }).enabled === false) {
      logInfo("disabled via plugin option enabled=false; emitting nothing");
      recordState(false, "switched off in the plugin options");
      return () => {};
    }
    // 3. opencode plugin control (-galaxy-factory-tracing) — handled by
    //    opencode itself: the plugin is never loaded, so nothing to do here.

    // ---- Dynamic imports under try/catch (fail-open) -------------------------
    let deps: PluginDeps;
    try {
      const [packages, { mask }, { createRunTracer }] = await Promise.all([
        import(depsModule()) as Promise<typeof import("./packages.ts")>,
        import("./masking.ts"),
        import("./runs.ts"),
      ]);
      deps = {
        resolveCredentials: packages.resolveCredentials,
        mask,
        createRunTracer,
        LangfuseSpanProcessor: packages.LangfuseSpanProcessor,
        startObservation: packages.startObservation as unknown as StartObservationFn,
        createTraceId: packages.createTraceId,
        setLangfuseTracerProvider: packages.setLangfuseTracerProvider as unknown as PluginDeps["setLangfuseTracerProvider"],
        BasicTracerProvider: packages.BasicTracerProvider as unknown as PluginDeps["BasicTracerProvider"],
      };
    } catch (error) {
      logWarn(`tracing dependencies unavailable; plugin disabled for this session (${describe(error)})`);
      recordState(false, describe(error));
      return () => {};
    }

    // ---- Credential resolution (fail-open) -----------------------------------
    const credentials = await deps.resolveCredentials();
    if (!credentials) {
      // resolveCredentials already logged one value-free WARNING.
      logInfo("credentials unavailable; plugin disabled for this session");
      recordState(false, "the galaxy/langfuse secret could not be read; the AWS session may have expired");
      return () => {};
    }

    // ---- Langfuse SDK setup ---------------------------------------------------
    const environment = process.env.GALAXY_FACTORY_TRACING_ENV ?? "dev";
    // One OpenCode server loads this plugin for every checkout, so all of them
    // share the first exporter, and none shuts it down: that would silence the
    // others. Langfuse gets its own tracer provider: OpenTelemetry keeps only
    // the first global one of a process, so a global one is ignored, without an
    // error, whenever anything registered before us.
    const shared = globalThis as { [EXPORTER]?: Exporter };
    try {
      if (!shared[EXPORTER]) {
        const spanProcessor = new deps.LangfuseSpanProcessor({
          // Credentials passed explicitly (never via LANGFUSE_* env — design).
          publicKey: credentials.publicKey,
          secretKey: credentials.secretKey,
          baseUrl: credentials.baseUrl,
          environment,
          // The mask callback is fail-closed (masking.ts) and is deliberately
          // NOT wrapped in a try/catch here — TM-LF-01.
          mask: ({ data }: { data: unknown }) => deps.mask(data),
        });
        deps.setLangfuseTracerProvider(new deps.BasicTracerProvider({ spanProcessors: [spanProcessor] }));
        shared[EXPORTER] = spanProcessor;
      }
    } catch (error) {
      logWarn(`Langfuse SDK init failed; plugin disabled for this session (${describe(error)})`);
      recordState(false, describe(error));
      return () => {};
    }

    recordState(true, "nothing sent yet");
    // Send after every subagent and record the outcome, so that the dashboard
    // warns when traces do not arrive. Never awaited by the factory.
    const sendAndRecord = async (): Promise<void> => {
      try {
        await shared[EXPORTER]?.forceFlush();
        recordState(true, "");
      } catch (error) {
        logWarn(`traces were not accepted (${describe(error)})`);
        recordState(false, `Langfuse did not accept the last traces (${describe(error)})`);
      }
    };

    // ---- Run/stage state machine ---------------------------------------------
    const factory = new LangfuseObservationFactory(deps.startObservation);
    const runTracer = deps.createRunTracer({
      tracer: factory,
      createTraceId: deps.createTraceId,
      project: "galaxy-2-0",
      environment,
      readFirstMessage: (sessionID) => readFirstUserMessage(ctx, sessionID),
      warn: (message) => logWarn(message),
    });

    // ---- Hook wiring (every body try/catch — fail-open) ----------------------
    const registrations: { dispose(): Promise<void> }[] = [];
    const guard = (fn: () => void | Promise<void>): (() => void | Promise<void>) => async () => {
      try {
        await fn();
      } catch (error) {
        logError("hook error (swallowed; factory unaffected)", error);
      }
    };

    try {
      registrations.push(
        await ctx.tool.hook("execute.before", (event) =>
          guard(() => {
            // SEC-LF-02 / RC-1 (design › Run and stage detection, item 1):
            // record the subagent-dispatch tool's input (the handoff text
            // is the task prompt) so a child session whose first-message
            // read fails can fall back to it (runs.ts resolveHandoff).
            // m-0985: opencode 2.4.5 names the dispatch tool `subagent`
            // (not `task`); both are matched for forward/backward
            // compatibility.
            if (event.tool === "subagent" || event.tool === "task") {
              runTracer.onTaskDispatch({ input: event.input, parentID: event.sessionID, callID: event.id });
            }
            runTracer.onToolBefore({
              sessionID: event.sessionID,
              callID: event.id,
              tool: event.tool,
              input: event.input,
            });
          })(),
        ),
      );
      registrations.push(
        await ctx.tool.hook("execute.after", (event) =>
          guard(() => {
            const result = event.status === "completed" ? event.result : undefined;
            return runTracer.onToolAfter({
              sessionID: event.sessionID,
              callID: event.id,
              status: event.status,
              result,
              error: event.status === "error" ? event.error : undefined,
              childSessionID: runningChild(result),
            });
          })(),
        ),
      );
      registrations.push(
        await ctx.session.hook("context", (event) =>
          guard(() => {
            runTracer.onModelCallStart({
              sessionID: event.sessionID,
              model: event.model?.id,
            });
          })(),
        ),
      );
      registrations.push(
        await ctx.session.hook("http.response", (event) =>
          guard(() => {
            runTracer.onModelCallEnd({ sessionID: event.sessionID, kind: event.kind });
          })(),
        ),
      );
    } catch (error) {
      logWarn(`hook registration failed; tracing degraded (${describe(error)})`);
    }

    // ---- Event subscription (fail-open) --------------------------------------
    const controller = new AbortController();
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({
          types: [...SUBSCRIBED_EVENT_TYPES],
          signal: controller.signal,
        })) {
          try {
            await handleEvent(event, runTracer, ctx);
            if (ENDED.has(event.type)) void sendAndRecord();
          } catch (error) {
            logError("event handler error (swallowed; factory unaffected)", error);
          }
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          logWarn(`event stream ended (${describe(error)})`);
        }
      }
    })();

    // ---- Cleanup --------------------------------------------------------------
    return async () => {
      controller.abort();
      for (const registration of registrations) {
        try {
          await registration.dispose();
        } catch {
          // best-effort
        }
      }
      try {
        await runTracer.shutdown();
      } catch (error) {
        logError("run tracer shutdown error", error);
      }
      try {
        await shared[EXPORTER]?.forceFlush();
      } catch (error) {
        logError("trace flush error", error);
      }
      logInfo("plugin unloaded; traces flushed");
    };
  },
});

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

interface StartObservationOptions {
  asType?: string;
  parentSpanContext?: SpanContextLike;
}
type StartObservationFn = (
  name: string,
  attributes: Record<string, unknown> | undefined,
  options: StartObservationOptions | undefined,
) => LangfuseObsLike;

interface PluginDeps {
  resolveCredentials: (typeof import("./credentials.ts"))["resolveCredentials"];
  mask: (typeof import("./masking.ts"))["mask"];
  createRunTracer: (typeof import("./runs.ts"))["createRunTracer"];
  LangfuseSpanProcessor: new (params: Record<string, unknown>) => Exporter;
  startObservation: StartObservationFn;
  createTraceId: (seed?: string) => Promise<string>;
  setLangfuseTracerProvider: (provider: object) => void;
  BasicTracerProvider: new (params: Record<string, unknown>) => object;
}

function describe(error: unknown): string {
  return error instanceof Error ? `${error.name}: ${error.message}` : String(error);
}

/**
 * A Langfuse observation handle implementing the runs.ts Observation seam.
 *
 * NOTE (m-0983): opencode loads this plugin through Node's strip-only
 * TypeScript loader, which rejects TS parameter properties
 * (`ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX`). Every class here must therefore
 * use explicit field declarations + constructor assignment — never
 * parameter properties, enums, namespaces or decorators.
 */
class LangfuseObservationHandle {
  private readonly obs: LangfuseObsLike;

  constructor(obs: LangfuseObsLike) {
    this.obs = obs;
  }

  update(fields: { input?: unknown; output?: unknown; metadata?: Record<string, unknown> }): void {
    const attributes: Record<string, unknown> = {};
    if (fields.input !== undefined) attributes.input = fields.input;
    if (fields.output !== undefined) attributes.output = fields.output;
    if (fields.metadata !== undefined) attributes.metadata = fields.metadata;
    this.obs.update(attributes);
  }

  end(): void {
    this.obs.end();
  }

  spanContext(): SpanContextLike {
    return this.obs.otelSpan.spanContext();
  }
}

/** ObservationFactory backed by Langfuse startObservation (explicit parenting). */
class LangfuseObservationFactory {
  private readonly startObservation: StartObservationFn;

  constructor(startObservation: StartObservationFn) {
    this.startObservation = startObservation;
  }

  openStageSegment(params: {
    name: string;
    traceId: string;
    tags: string[];
    metadata: Record<string, unknown>;
  }): LangfuseObservationHandle {
    const span = this.startObservation(
      params.name,
      { metadata: params.metadata },
      {
        asType: "span",
        // Deterministic trace id: the documented predetermined-trace-id pattern.
        parentSpanContext: { traceId: params.traceId, spanId: PLACEHOLDER_PARENT_SPAN_ID, traceFlags: 1 },
      },
    );
    // Trace tags: the OTel string-array attribute propagateAttributes itself uses.
    span.otelSpan.setAttribute("langfuse.trace.tags", params.tags);
    return new LangfuseObservationHandle(span);
  }

  openChild(
    parent: LangfuseObservationHandle,
    params: { name: string; asType: string; model?: string; input?: unknown; metadata?: Record<string, unknown> },
  ): LangfuseObservationHandle {
    const attributes: Record<string, unknown> = {};
    if (params.input !== undefined) attributes.input = params.input;
    if (params.metadata !== undefined) attributes.metadata = params.metadata;
    if (params.model !== undefined) attributes.model = params.model;
    const child = this.startObservation(params.name, attributes, {
      asType: params.asType,
      // Explicit parenting via the parent's OTel span context (works for every
      // observation type — LangfuseAgent/Tool/Generation lack .startObservation).
      parentSpanContext: parent.spanContext(),
    });
    return new LangfuseObservationHandle(child);
  }
}

/** Read a session's first user message (the handoff text) for runs.ts. */
async function readFirstUserMessage(
  ctx: CtxLike,
  sessionID: string,
): Promise<string | null> {
  try {
    const messages = await ctx.session.context({ sessionID });
    for (const message of messages) {
      if (message.type === "user" && typeof message.text === "string") return message.text;
    }
    return null;
  } catch {
    return null;
  }
}

/**
 * The session a background subagent dispatch reports: its result carries
 * `output: { sessionID, status: "running" }`. A finished (blocking) call has
 * another status, and its session already ended.
 */
function runningChild(result: unknown): string | undefined {
  const output = (result as { output?: { sessionID?: unknown; status?: unknown } } | undefined)?.output;
  return output?.status === "running" && typeof output.sessionID === "string" ? output.sessionID : undefined;
}

/** A message's text: user messages carry `text`, assistant messages carry `content` parts. */
function messageText(message: MessageLike | undefined): string {
  if (typeof message?.text === "string") return message.text;
  if (!Array.isArray(message?.content)) return "";
  return message.content
    .filter((part) => part?.type === "text" && typeof part.text === "string")
    .map((part) => part.text)
    .join("\n");
}

/** Read a session's last message text (the subagent's final handoff) best-effort. */
async function readLastMessageText(
  ctx: CtxLike,
  sessionID: string,
): Promise<string | undefined> {
  try {
    const messages = await ctx.session.context({ sessionID });
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const text = messageText(messages[i]);
      if (text) return text;
    }
    return undefined;
  } catch {
    return undefined;
  }
}

type RunTracerLike = {
  onChildSessionCreated(event: { sessionID: string; parentID: string; handoffText?: string }): Promise<void>;
  onSessionEnd(event: { sessionID: string; reason: "idle" | "error" | "deleted"; output?: string }): void;
  onUsage(event: { sessionID: string; tokens?: unknown; cost?: unknown }): void;
};

interface MessageLike {
  type?: string;
  text?: string;
  content?: readonly { type?: string; text?: string }[];
}

type CtxLike = {
  session: { context(input: { sessionID: string }): Promise<readonly MessageLike[]> };
};

/** Dispatch one subscribed event into the run tracer (fail-open at the caller). */
async function handleEvent(event: { type: string; data?: Record<string, unknown> }, runTracer: RunTracerLike, ctx: CtxLike): Promise<void> {
  const data = event.data ?? {};
  const sessionID = typeof data.sessionID === "string" ? data.sessionID : undefined;
  switch (event.type) {
    case "session.created": {
      const parentID = typeof data.parentID === "string" ? data.parentID : undefined;
      // Only child sessions (dispatched subagents) are traced.
      if (sessionID && parentID) {
        await runTracer.onChildSessionCreated({ sessionID, parentID });
      }
      return;
    }
    case "session.idle":
    case "session.execution.succeeded":
    case "session.execution.failed":
    case "session.execution.interrupted":
    case "session.deleted": {
      if (!sessionID) return;
      const done = event.type === "session.idle" || event.type === "session.execution.succeeded";
      const reason = done ? "idle" : event.type === "session.deleted" ? "deleted" : "error";
      const output = await readLastMessageText(ctx, sessionID);
      runTracer.onSessionEnd({ sessionID, reason, output });
      return;
    }
    case "session.usage.updated": {
      if (!sessionID) return;
      runTracer.onUsage({
        sessionID,
        tokens: data.tokens,
        cost: data.cost,
      });
      return;
    }
    default:
      // Unsubscribed/unknown type — ignored (over-subscription is safe).
      return;
  }
}
