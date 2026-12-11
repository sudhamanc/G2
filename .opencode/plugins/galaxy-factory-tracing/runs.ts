/**
 * Run/stage state machine and observation handles (task 3.4).
 *
 * Design › Run and stage detection. One trace per (change, stage) segment:
 * first sight opens the root span `factory-stage:<change>:<stage>` with a
 * deterministic traceId from createTraceId("galaxy-factory:<change>:<stage>")
 * (recomputable from a factory-log entry). Subagent agent observations are
 * `asType: "agent"`, named by the handoff `role:` with `#2`/`#3` suffixes for
 * repeat dispatches within one segment, held in a Map<sessionID, observation>
 * and ended on session idle/error/deleted with the parseable handoff summary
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
  role: string;
  segment: Segment;
  agent: Observation;
  generations: Observation[];
}

export interface RunTracerDeps {
  tracer: ObservationFactory;
  createTraceId: (seed: string) => Promise<string>;
  environment: string;
  maxObservationChars?: number;
  /** Reads a session's first message (ctx.session.context); the handoff fallback source. */
  readFirstMessage?: (sessionID: string) => Promise<string | null>;
  warn?: (message: string) => void;
}

/** Best-effort: a handoff block's `summary:` line when present, else the raw text. */
function extractHandoffSummary(text: string): string {
  const match = /^summary:\s*(.+)$/m.exec(text);
  return match && match[1] ? match[1] : text;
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
  private readonly sessions = new Map<string, SessionState>();
  private readonly pendingTools = new Map<string, Observation>();
  private currentSegment: Segment | null = null;
  private lastTaskHandoff: HandoffBlock | null = null;
  private ended = false;

  constructor(deps: RunTracerDeps) {
    this.deps = deps;
    this.maxChars = deps.maxObservationChars ?? maxObservationChars();
  }

  private warn(message: string): void {
    this.deps.warn?.(message);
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
    if (this.ended) return;
    const handoff = await this.resolveHandoff(event);
    if (!handoff) {
      this.warn(`no parseable FACTORY HANDOFF for child session ${event.sessionID}; not traced`);
      return;
    }
    const segment = await this.openSegment(handoff.change, handoff.stage);
    const role = handoff.role;
    const count = (segment.roleCounts.get(role) ?? 0) + 1;
    segment.roleCounts.set(role, count);
    const name = count === 1 ? role : `${role}#${count}`;
    const agent = this.deps.tracer.openChild(segment.root, {
      name,
      asType: "agent",
      input: event.handoffText !== undefined ? this.truncate(event.handoffText) : undefined,
      metadata: { change: handoff.change, stage: handoff.stage, role, sessionID: event.sessionID },
    });
    this.sessions.set(event.sessionID, {
      sessionID: event.sessionID,
      role,
      segment,
      agent,
      generations: [],
    });
  }

  private async resolveHandoff(event: ChildSessionCreatedEvent): Promise<HandoffBlock | null> {
    // Primary: the child session's first message.
    let text = event.handoffText;
    if (text === undefined && this.deps.readFirstMessage) {
      try {
        text = (await this.deps.readFirstMessage(event.sessionID)) ?? undefined;
      } catch {
        text = undefined;
      }
    }
    if (text !== undefined) {
      const parsed = parseHandoff(text);
      if (parsed) return parsed;
    }
    // Fallback: the most recent recorded task-dispatch handoff.
    return this.lastTaskHandoff;
  }

  private async openSegment(change: string, stage: string): Promise<Segment> {
    const key = this.segmentKey(change, stage);
    const existing = this.segments.get(key);
    if (existing) {
      this.currentSegment = existing;
      return existing;
    }
    const traceId = await this.deps.createTraceId(`galaxy-factory:${change}:${stage}`);
    const root = this.deps.tracer.openStageSegment({
      name: `factory-stage:${change}:${stage}`,
      traceId,
      tags: ["source=factory", `change=${change}`, `stage=${stage}`, `environment=${this.deps.environment}`],
      metadata: { change, stage, startedAt: new Date().toISOString() },
    });
    const segment: Segment = { change, stage, root, roleCounts: new Map(), factoryAgent: null };
    this.segments.set(key, segment);
    this.currentSegment = segment;
    return segment;
  }

  /** Record a subagent-dispatch tool call so a child session can fall back to its handoff. */
  onTaskDispatch(event: TaskDispatchEvent): void {
    const prompt = extractTaskPrompt(event.input);
    if (prompt === null) return;
    const parsed = parseHandoff(prompt);
    if (parsed) this.lastTaskHandoff = parsed;
  }

  /** A tool call is about to run in some session. */
  onToolBefore(event: ToolBeforeEvent): void {
    if (this.ended) return;
    const parent = this.observationParentFor(event.sessionID);
    if (!parent) return;
    const tool = this.deps.tracer.openChild(parent, {
      name: event.tool,
      asType: "tool",
      input: this.truncate(event.input),
    });
    this.pendingTools.set(event.callID, tool);
  }

  /** A tool call finished; pair it by call id and end the tool observation. */
  onToolAfter(event: ToolAfterEvent): void {
    const tool = this.pendingTools.get(event.callID);
    if (!tool) return;
    this.pendingTools.delete(event.callID);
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
    if (!session) return;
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

  /** A session went idle / errored / was deleted: end its agent observation. */
  onSessionEnd(event: SessionEndEvent): void {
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
   * current segment for the factory root session (best-effort).
   */
  private observationParentFor(sessionID: string): Observation | null {
    const session = this.sessions.get(sessionID);
    if (session) return session.agent;
    const segment = this.currentSegment;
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
    this.currentSegment = null;
  }
}

export function createRunTracer(deps: RunTracerDeps): FactoryRunTracer {
  return new FactoryRunTracer(deps);
}
