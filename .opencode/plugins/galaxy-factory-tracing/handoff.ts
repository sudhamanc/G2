/**
 * FACTORY HANDOFF block parser (task 3.3).
 *
 * Design › Run and stage detection: the authoritative change-id/stage
 * source is the FACTORY HANDOFF block (AGENTS.md §4.3), not the factory
 * log — every subagent prompt begins with it and carries `change:`,
 * `stage:` and `role:` lines. Used on child-session first messages, with
 * the `task` tool's `execute.before` input (the handoff text is the task
 * prompt) as the recorded fallback (runs.ts).
 *
 * The design's regex is `^FACTORY HANDOFF\nchange: (.+)\nstage: (.+)\n...`;
 * this is a line-based generalisation of it: the block must start the
 * message (leading whitespace tolerated), the header is the contiguous
 * run of `key: value` lines after it (parsing stops at the first blank or
 * non-key line, so prose later in the prompt can never contribute a
 * field), and `change`, `stage` and `role` are all required. `role` is
 * read from `role:` (the factory dispatch shape) or `agent:` (the
 * AGENTS.md §4.3 return-block shape). A block missing any required field
 * is not a parseable handoff → null (no trace for that dispatch, rather
 * than a spec-violating generic name).
 */

export interface HandoffBlock {
  /** The change id, e.g. `add-langfuse-observability`. */
  change: string;
  /** The stage, e.g. `build`. */
  stage: string;
  /** The subagent role, e.g. `agent-developer` (from `role:` or `agent:`). */
  role: string;
}

const HANDOFF_HEADER = "FACTORY HANDOFF";

/** A header field line: `key: value`, key without spaces. */
const FIELD_RE = /^([A-Za-z][\w-]*):\s*(.*)$/;

export function parseHandoff(text: string): HandoffBlock | null {
  // The block starts the message (leading whitespace tolerated).
  const trimmed = text.replace(/^\s+/, "");
  if (!trimmed.startsWith(HANDOFF_HEADER)) return null;
  // The header must be on its own line, not a longer word.
  const afterHeader = trimmed.slice(HANDOFF_HEADER.length);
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
  if (!change || !stage || !role) return null;
  return { change, stage, role };
}
