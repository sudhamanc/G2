/**
 * FACTORY HANDOFF block parser (task 3.3).
 *
 * Design › Run and stage detection: the authoritative change-id/stage
 * source is the FACTORY HANDOFF block (AGENTS.md §4.3) that every
 * subagent prompt begins with. Parses `change:`, `stage:` and `role:`
 * lines. Used on child-session first messages, with the `task` tool's
 * `execute.before` input as the recorded fallback.
 *
 * Skeleton: implemented in group 3 (task 3.3).
 */

export interface HandoffBlock {
  change: string;
  stage: string;
  role: string;
}

export function parseHandoff(_text: string): HandoffBlock | null {
  // Skeleton: returns null until task 3.3 lands.
  return null;
}
