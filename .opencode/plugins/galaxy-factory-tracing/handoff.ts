/**
 * FACTORY HANDOFF block parser (task 3.3).
 *
 * Design › Run and stage detection: the authoritative change-id/stage
 * source is the FACTORY HANDOFF block (AGENTS.md §4.3), not the factory
 * log — every subagent prompt begins with it and carries `change:`,
 * `stage:` and `role:` lines. Used on child-session first messages, with
 * the subagent-dispatch tool's `execute.before` input (the handoff text
 * is the task prompt; opencode 2.4.5 names it `subagent`, not `task` —
 * m-0985) as the recorded fallback (runs.ts).
 *
 * The design's regex is `^FACTORY HANDOFF\nchange: (.+)\nstage: (.+)\n...`;
 * this is a line-based generalisation of it: the block must start the
 * message (leading whitespace tolerated, and — m-0985 — the known
 * opencode subagent preamble `You are a subagent spawned by another
 * session.` tolerated as exactly one leading line, bounded so the block
 * still starts the message after it), the header is the contiguous
 * run of `key: value` lines after it (parsing stops at the first blank or
 * non-key line, so prose later in the prompt can never contribute a
 * field), and `change`, `stage` and `role` are all required. `role` is
 * read from `role:` (the factory dispatch shape) or `agent:` (the
 * AGENTS.md §4.3 return-block shape). A block missing any required field
 * is not a parseable handoff → null (no trace for that dispatch, rather
 * than a spec-violating generic name).
 *
 * SEC-LF-01 (review-security): `change`, `stage` and `role` flow into
 * attributes the SDK mask does NOT cover — the segment root span name
 * `factory-stage:<change>:<stage>`, the trace tags `change=`/`stage=` and
 * the agent observation name `<role>` (runs.ts). They are therefore
 * validated against a bounded identifier shape (80 characters for a change,
 * 64 for stage and role; change
 * ids are kebab-case by convention, stages come from the fixed stage set,
 * roles are agent ids) and a mismatch rejects the whole block → null
 * (dispatch untraced, fail-safe), so arbitrary content — e.g. a
 * secret-shaped string riding the TM-LF-08 prompt-injection path — can
 * never reach an unmasked span name or trace tag.
 */

export interface HandoffBlock {
  /** The change id, e.g. `add-langfuse-observability`. */
  change: string;
  /** The stage, e.g. `build`. */
  stage: string;
  /** The subagent role, e.g. `agent-developer` (from `role:` or `agent:`). */
  role: string;
  /** New dispatches use standalone UUIDs. Older handoffs omit this field. */
  run?: string;
}

const HANDOFF_HEADER = "FACTORY HANDOFF";

/**
 * m-0985: opencode 2.4.5 prepends this exact line to every child
 * session's first user message. It is tolerated as a single leading line
 * (followed by a line break) before the FACTORY HANDOFF header — bounded,
 * so nothing else may precede the block.
 */
const SUBAGENT_PREAMBLE = "You are a subagent spawned by another session.";

/** A header field line: `key: value`, key without spaces. */
const FIELD_RE = /^([A-Za-z][\w-]*):\s*(.*)$/;

/**
 * SEC-LF-01: the identifier shape change/stage/role must have to be
 * exported into unmasked span names and trace tags (bounded, no spaces,
 * no punctuation beyond `._-`).
 */
const CHANGE_RE = /^[A-Za-z0-9._-]{1,80}$/;
const IDENTIFIER_RE = /^[A-Za-z0-9._-]{1,64}$/;
const RUN_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function parseHandoff(text: string): HandoffBlock | null {
  // The block starts the message (leading whitespace tolerated).
  let candidate = text.replace(/^\s+/, "");
  // m-0985: tolerate exactly the known opencode subagent preamble as one
  // leading line (then a line break + optional whitespace). Anything else
  // before the header — including extra text on the preamble's own line —
  // still rejects, preserving the "the block starts the message" intent.
  if (candidate.startsWith(SUBAGENT_PREAMBLE)) {
    const rest = candidate.slice(SUBAGENT_PREAMBLE.length);
    if (rest === "" || rest[0] === "\n" || rest[0] === "\r") {
      candidate = rest.replace(/^\r?\n/, "").replace(/^\s+/, "");
    }
  }
  if (!candidate.startsWith(HANDOFF_HEADER)) return null;
  // The header must be on its own line, not a longer word.
  const afterHeader = candidate.slice(HANDOFF_HEADER.length);
  if (afterHeader.length > 0 && afterHeader[0] !== "\n" && afterHeader[0] !== "\r") return null;

  // Parse the contiguous header block of `key: value` lines. Drop the
  // header's own trailing newline first so it is not seen as a blank line.
  const body = afterHeader.replace(/^\r?\n/, "");
  const fields: Record<string, string> = {};
  for (const line of body.split(/\r?\n/)) {
    if (line.trim() === "") break;
    const match = FIELD_RE.exec(line);
    if (!match) break;
    const key = match[1]!.toLowerCase();
    const value = (match[2] ?? "").trim();
    if (!(key in fields)) fields[key] = value;
  }

  const change = fields["change"];
  const stage = fields["stage"];
  const role = fields["role"] ?? fields["agent"];
  // SEC-LF-01: reject anything that is not identifier-shaped — these
  // values become unmasked span names / trace tags downstream.
  if (!change || !stage || !role) return null;
  if (!CHANGE_RE.test(change) || !IDENTIFIER_RE.test(stage) || !IDENTIFIER_RE.test(role)) {
    return null;
  }
  const run = fields["run"];
  if (run !== undefined && !RUN_RE.test(run)) return null;
  return run ? { change, stage, role, run } : { change, stage, role };
}
