/**
 * Run/stage state machine and observation handles (task 3.4).
 *
 * Design › Run and stage detection. One trace per (change, stage) segment:
 * first sight opens the root span `factory-stage:<change>:<stage>` with a
 * deterministic traceId from createTraceId("galaxy-factory:<change>:<stage>")
 * (recomputable from a factory-log entry). Subagent agent observations are
 * `asType: "agent"`, named by the handoff `role:` with `#2`/`#3` suffixes for
 * repeat dispatches within one segment, held in a Map<sessionID, observation>
 * and ended when its round finishes, fails or is deleted, with the parseable handoff summary
 * as output. Tool observations (`asType: "tool"`, paired by the tool call id)
 * and generations (`asType: "generation"`, FIFO context/http.response pairing)
 * nest under the session's agent observation.
 *
 * Every observation input/output passes through truncateForObservation
 * (default 8000 chars, GALAXY_FACTORY_TRACING_MAX_OBSERVATION_CHARS
 * overridable) BEFORE it is set on the span — masking then runs on the
 * truncated value at export (TM-LF-02 size cap).
 *
 * Langfuse is NOT imported here: the observation factory and createTraceId
 * are injected (index.ts wires the real Langfuse implementations under its
 * dynamic-import try/catch; the vitest suite injects fakes). This keeps the
 * state machine pure, testable and free of SDK load order concerns.
 *
 * Attribute-coverage constraint (design › Mask error behavior (3)): the SDK
 * mask only covers observation/trace input/output and observation metadata,
 * so secret-derived content (tool inputs/outputs, handoff summaries) goes
 * ONLY into observation input/output/metadata here — never into span names
 * or custom attributes (change/stage/role/sessionID are non-secret
 * identifiers by design).
 */

import { parseHandoff, type HandoffBlock } from "./handoff.ts";

export const DEFAULT_MAX_OBSERVATION_CHARS = 8000;

export function maxObservationChars(): number {
  const raw = process.env.GALAXY_FACTORY_TRACING_MAX_OBSERVATION_CHARS;
  const parsed = raw ? Number.parseInt(raw, 10) : Number.NaN;
  return Number.isFinite(parsed) && parsed > 0 ? parsed : DEFAULT_MAX_OBSERVATION_CHARS;
}

function safeStringify(value: unknown): string {
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value) ?? String(value);
  } catch {
    return String(value);
  }
}

/**
 * Head-kept truncation with a marker; applied BEFORE masking (TM-LF-02).
 * Non-string values are stringified first so the cap bounds every recorded
 * input/output regardless of shape.
 */
export function truncateForObservation(value: unknown, maxChars: number = maxObservationChars()): string {
  const text = safeStringify(value);
  if (text.length <= maxChars) return text;
  const dropped = text.length - maxChars;
  return `${text.slice(0, maxChars)}…[truncated ${dropped} chars]…`;
}

// ---------------------------------------------------------------------------
// Observation abstraction (a LangfuseSpan satisfies Observation; tests fake it)
// ---------------------------------------------------------------------------

export interface ObservationUpdate {
  input?: unknown;
  output?: unknown;
  metadata?: Record<string, unknown>;
}

export interface Observation {
  update(fields: ObservationUpdate): void;
  end(): void;
}

export type ObservationType = "agent" | "tool" | "generation" | "span";

export interface StageSegmentParams {
  name: string;
  traceId: string;
  tags: string[];
  metadata: Record<string, unknown>;
}

export interface ChildObservationParams {
  name: string;
  asType: ObservationType;
  model?: string;
  input?: unknown;
  metadata?: Record<string, unknown>;
}

export interface ObservationFactory {
  /** Open a stage-segment root span with a predetermined (deterministic) trace id. */
  openStageSegment(params: StageSegmentParams): Observation;
  /** Open a child observation under an explicit parent (not context-dependent). */
  openChild(parent: Observation, params: ChildObservationParams): Observation;
}

// ---------------------------------------------------------------------------
// Normalized input events (index.ts adapts the opencode hook/event shapes)
// ---------------------------------------------------------------------------

export interface ChildSessionCreatedEvent {
  sessionID: string;
  parentID: string;
  /** The child session's first message, when the caller already read it. */
  handoffText?: string;
}

export interface TaskDispatchEvent {
  parentID: string;
  callID: string;
  /**
   * The subagent-dispatch tool's execute.before input (opencode 2.4.5
   * names it `subagent`; `task` is also matched — m-0985); the handoff
   * text is the task prompt.
   */
  input: unknown;
}

export interface ToolBeforeEvent {
  sessionID: string;
  callID: string;
  tool: string;
  input: unknown;
}

export interface ToolAfterEvent {
  sessionID: string;
  callID: string;
  status: "completed" | "error";
  result?: unknown;
  error?: unknown;
  /** The subagent session a background dispatch started or resumed. */
  childSessionID?: string;
}

export interface ModelCallStartEvent {
  sessionID: string;
  model?: string;
}

export interface ModelCallEndEvent {
  sessionID: string;
  /** The http.response `kind`; only "primary" pairs with a context-hook generation. */
  kind: string;
}

export interface UsageEvent {
  sessionID: string;
  tokens?: unknown;
  cost?: unknown;
}

export interface SessionEndEvent {
  sessionID: string;
  reason: "idle" | "error" | "deleted";
  /** The subagent's final message, when the caller could read it. */
  output?: string;
}

// ---------------------------------------------------------------------------
// State machine
// ---------------------------------------------------------------------------

interface Segment {
  change: string;
  stage: string;
  root: Observation;
  roleCounts: Map<string, number>;
  factoryAgent: Observation | null;
}

interface SessionState {
  sessionID: string;
  parentID: string;
  role: string;
  segment: Segment;
  agent: Observation;
  generations: Observation[];
}

/** A subagent-dispatch call still in flight. */
interface Dispatch {
  handoff: HandoffBlock | null;
  /** A child session already used, or made ambiguous, this fallback. */
  spent: boolean;
}

export interface RunTracerDeps {
  tracer: ObservationFactory;
  createTraceId: (seed: string) => Promise<string>;
  environment: string;
  /** Project tag (`project=<slug>`) so several projects can share one Langfuse project. */
  project?: string;
  maxObservationChars?: number;
  /** Reads a session's first message (ctx.session.context); the handoff fallback source. */
  readFirstMessage?: (sessionID: string) => Promise<string | null>;
  warn?: (message: string) => void;
}

/** Emit only the summary, with the legacy line format still supported. */
function extractHandoffSummary(text: string): string {
  const start = text.lastIndexOf("```json");
  if (start >= 0) {
    const body = text.slice(start + 7).trim();
    if (body.length > 65539 || !body.endsWith("```")) return "";
    try {
      const result: unknown = JSON.parse(body.slice(0, -3));
      return result && typeof result === "object" && "summary" in result && typeof result.summary === "string"
        ? result.summary
        : "";
    } catch {
      return "";
    }
  }
  return /^summary:[ \t]*(.+)$/m.exec(text)?.[1] ?? "";
}

/** Extract the task prompt (the handoff text) from a subagent-dispatch tool input. */
function extractTaskPrompt(input: unknown): string | null {
  if (typeof input === "string") return input;
  if (input !== null && typeof input === "object") {
    const record = input as Record<string, unknown>;
    for (const key of ["prompt", "description", "task", "message"]) {
      const value = record[key];
      if (typeof value === "string" && value.length > 0) return value;
    }
  }
  return null;
}

export class FactoryRunTracer {
  private readonly deps: RunTracerDeps;
  private readonly maxChars: number;
  private readonly segments = new Map<string, Segment>();
  private readonly opening = new Map<string, Promise<Segment | null>>();
  private readonly sessions = new Map<string, SessionState>();
  private readonly pendingTools = new Map<string, Observation>();
  private readonly dispatches = new Map<string, Map<string, Dispatch>>();
  /** The latest handoff of each session, linked by the dispatch call that named it. */
  private readonly linked = new Map<string, HandoffBlock>();
  /** The model call in flight in each session that has no agent observation (yet). */
  private readonly earlyCalls = new Map<string, ModelCallStartEvent>();
  private ended = false;

  constructor(deps: RunTracerDeps) {
    this.deps = deps;
    this.maxChars = deps.maxObservationChars ?? maxObservationChars();
  }

  private warn(message: string): void {
    this.deps.warn?.(message);
  }

  private warnUntraced(sessionID: string): void {
    this.warn(`no parseable FACTORY HANDOFF for child session ${sessionID}; not traced`);
  }

  private segmentKey(change: string, stage: string): string {
    return `${change}\u0000${stage}`;
  }

  private truncate(value: unknown): string {
    return truncateForObservation(value, this.maxChars);
  }

  /**
   * A child session (dispatched subagent) was created. Resolve its handoff
   * (first message, else the recorded task-dispatch fallback), open or reuse
   * the (change, stage) segment, and open the role-named agent observation.
   */
  async onChildSessionCreated(event: ChildSessionCreatedEvent): Promise<void> {
    if (this.ended || this.sessions.has(event.sessionID)) return;
    const handoff = await this.resolveHandoff(event);
    if (this.ended) return;
    if (!handoff) {
      // With a dispatch still in flight, its result will name the session.
      if (!this.dispatches.has(event.parentID)) this.warnUntraced(event.sessionID);
      return;
    }
    await this.openAgent(event, handoff);
  }

  /** Open the role-named agent observation of a subagent session, once per round. */
  private async openAgent(event: ChildSessionCreatedEvent, handoff: HandoffBlock): Promise<void> {
    if (this.ended || this.sessions.has(event.sessionID)) return;
    const segment = await this.openSegment(handoff.change, handoff.stage);
    if (!segment || this.ended || this.sessions.has(event.sessionID)) return;
    const role = handoff.role;
    const count = (segment.roleCounts.get(role) ?? 0) + 1;
    segment.roleCounts.set(role, count);
    const name = count === 1 ? role : `${role}#${count}`;
    const agent = this.deps.tracer.openChild(segment.root, {
      name,
      asType: "agent",
      input: event.handoffText !== undefined ? this.truncate(event.handoffText) : undefined,
      metadata: {
        change: handoff.change,
        stage: handoff.stage,
        role,
        sessionID: event.sessionID,
        ...(handoff.run ? { run: handoff.run } : {}),
      },
    });
    this.sessions.set(event.sessionID, {
      sessionID: event.sessionID,
      parentID: event.parentID,
      role,
      segment,
      agent,
      generations: [],
    });
    const early = this.earlyCalls.get(event.sessionID);
    this.earlyCalls.delete(event.sessionID);
    if (early) this.onModelCallStart(early);
  }

  private async resolveHandoff(event: ChildSessionCreatedEvent): Promise<HandoffBlock | null> {
    const linked = this.linked.get(event.sessionID);
    if (linked) return linked;
    // A session.created event names a parent but no tool call. Reserve the
    // fallback before awaiting context, and never guess between siblings.
    const calls = this.dispatches.get(event.parentID);
    const only = calls?.size === 1 ? calls.values().next().value : undefined;
    const fallback = only && !only.spent ? only.handoff : null;
    if (calls) for (const call of calls.values()) call.spent = true;
    // Primary: the child session's first message.
    let text = event.handoffText;
    if (text === undefined && this.deps.readFirstMessage) {
      try {
        text = (await this.deps.readFirstMessage(event.sessionID)) ?? undefined;
      } catch {
        text = undefined;
      }
    }
    return text === undefined ? fallback : parseHandoff(text);
  }

  private async openSegment(change: string, stage: string): Promise<Segment | null> {
    const key = this.segmentKey(change, stage);
    const existing = this.segments.get(key);
    if (existing) return existing;
    const pending = this.opening.get(key);
    if (pending) return pending;
    const creation = this.createSegment(key, change, stage);
    this.opening.set(key, creation);
    try {
      return await creation;
    } finally {
      this.opening.delete(key);
    }
  }

  private async createSegment(key: string, change: string, stage: string): Promise<Segment | null> {
    const traceId = await this.deps.createTraceId(`galaxy-factory:${change}:${stage}`);
    if (this.ended) return null;
    const root = this.deps.tracer.openStageSegment({
      name: `factory-stage:${change}:${stage}`,
      traceId,
      tags: [
        "source=factory",
        `change=${change}`,
        `stage=${stage}`,
        `environment=${this.deps.environment}`,
        ...(this.deps.project ? [`project=${this.deps.project}`] : []),
      ],
      metadata: { change, stage, startedAt: new Date().toISOString() },
    });
    const segment: Segment = { change, stage, root, roleCounts: new Map(), factoryAgent: null };
    this.segments.set(key, segment);
    return segment;
  }

  /** Record a subagent-dispatch tool call so a child session can fall back to its handoff. */
  onTaskDispatch(event: TaskDispatchEvent): void {
    if (this.ended) return;
    const prompt = extractTaskPrompt(event.input);
    const calls = this.dispatches.get(event.parentID) ?? new Map<string, Dispatch>();
    calls.set(event.callID, { handoff: prompt === null ? null : parseHandoff(prompt), spent: false });
    this.dispatches.set(event.parentID, calls);
  }

  /** A tool call is about to run in some session. */
  onToolBefore(event: ToolBeforeEvent): void {
    if (this.ended) return;
    const parent = this.observationParentFor(event.sessionID, event.callID);
    if (!parent) return;
    const tool = this.deps.tracer.openChild(parent, {
      name: event.tool,
      asType: "tool",
      input: this.truncate(event.input),
    });
    this.pendingTools.set(`${event.sessionID}\u0000${event.callID}`, tool);
  }

  /**
   * A tool call finished; pair it by call id and end the tool observation.
   * A background dispatch returns while its subagent is still starting, and
   * names the session: that links the handoff exactly, also between parallel
   * siblings. A follow-up without its own handoff continues the earlier one.
   */
  async onToolAfter(event: ToolAfterEvent): Promise<void> {
    const calls = this.dispatches.get(event.sessionID);
    const dispatch = calls?.get(event.callID);
    if (calls?.delete(event.callID) && !calls.size) this.dispatches.delete(event.sessionID);
    this.endTool(event);
    const child = event.childSessionID;
    if (this.ended || !dispatch || !child) return;
    const handoff = dispatch.handoff ?? this.linked.get(child);
    if (!handoff) {
      if (!this.sessions.has(child)) this.warnUntraced(child);
      return;
    }
    // Recorded before the first await, so a session.created event that
    // arrives meanwhile resolves to the same handoff.
    this.linked.set(child, handoff);
    await this.openAgent({ sessionID: child, parentID: event.sessionID }, handoff);
  }

  private endTool(event: ToolAfterEvent): void {
    const key = `${event.sessionID}\u0000${event.callID}`;
    const tool = this.pendingTools.get(key);
    if (!tool) return;
    this.pendingTools.delete(key);
    const output =
      event.status === "completed"
        ? this.truncate(event.result ?? "")
        : this.truncate(event.error ?? "");
    tool.update({ output });
    tool.end();
  }

  /** A model call is about to be dispatched in a subagent session (context hook). */
  onModelCallStart(event: ModelCallStartEvent): void {
    if (this.ended) return;
    const session = this.sessions.get(event.sessionID);
    if (!session) {
      // A subagent can start its first model call before its dispatch returns.
      this.earlyCalls.set(event.sessionID, event);
      return;
    }
    const generation = this.deps.tracer.openChild(session.agent, {
      name: `${session.role}:model-call`,
      asType: "generation",
      model: event.model,
    });
    session.generations.push(generation);
  }

  /** An HTTP response completed; end the oldest primary generation (FIFO pairing). */
  onModelCallEnd(event: ModelCallEndEvent): void {
    if (event.kind !== "primary") return;
    this.earlyCalls.delete(event.sessionID);
    const session = this.sessions.get(event.sessionID);
    if (!session) return;
    const generation = session.generations.shift();
    if (generation) generation.end();
  }

  /** Best-effort token/cost metadata from session.usage.* onto the latest generation. */
  onUsage(event: UsageEvent): void {
    const session = this.sessions.get(event.sessionID);
    if (!session) return;
    const generation = session.generations[session.generations.length - 1];
    if (!generation) return;
    generation.update({
      metadata: {
        usage: {
          tokens: event.tokens ?? null,
          cost: event.cost ?? null,
        },
      },
    });
  }

  /** A session finished its round / errored / was deleted: end its agent observation. */
  onSessionEnd(event: SessionEndEvent): void {
    this.dispatches.delete(event.sessionID);
    this.earlyCalls.delete(event.sessionID);
    if (event.reason === "deleted") this.linked.delete(event.sessionID);
    const session = this.sessions.get(event.sessionID);
    if (!session) return;
    // End dangling generations first (the design: dangling generations end on idle/error).
    for (const generation of session.generations) generation.end();
    session.generations = [];
    if (event.output !== undefined) {
      session.agent.update({ output: this.truncate(extractHandoffSummary(event.output)) });
    }
    session.agent.end();
    this.sessions.delete(event.sessionID);
  }

  /**
   * The observation a tool call nests under: the session's agent observation
   * for a tracked subagent, else a `factory` agent observation under the
   * parent's unambiguous active segment. Never borrow another root's span.
   */
  private observationParentFor(sessionID: string, callID: string): Observation | null {
    const session = this.sessions.get(sessionID);
    if (session) return session.agent;
    const handoff = this.dispatches.get(sessionID)?.get(callID)?.handoff;
    let segment = handoff ? this.segments.get(this.segmentKey(handoff.change, handoff.stage)) : undefined;
    if (handoff === undefined) {
      for (const child of this.sessions.values()) {
        if (child.parentID !== sessionID) continue;
        if (segment && segment !== child.segment) return null;
        segment = child.segment;
      }
    }
    if (!segment) return null;
    if (!segment.factoryAgent) {
      segment.factoryAgent = this.deps.tracer.openChild(segment.root, {
        name: "factory",
        asType: "agent",
      });
    }
    return segment.factoryAgent;
  }

  /** End every open observation (stage-segment roots included); idempotent. */
  async shutdown(): Promise<void> {
    if (this.ended) return;
    this.ended = true;
    for (const session of this.sessions.values()) {
      for (const generation of session.generations) generation.end();
      session.agent.end();
    }
    this.sessions.clear();
    for (const tool of this.pendingTools.values()) tool.end();
    this.pendingTools.clear();
    for (const segment of this.segments.values()) {
      if (segment.factoryAgent) segment.factoryAgent.end();
      segment.root.end();
    }
    this.segments.clear();
    this.dispatches.clear();
    this.linked.clear();
    this.earlyCalls.clear();
    this.opening.clear();
  }
}

export function createRunTracer(deps: RunTracerDeps): FactoryRunTracer {
  return new FactoryRunTracer(deps);
}
