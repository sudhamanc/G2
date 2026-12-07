/**
 * Run/stage state machine and observation handles (task 3.4).
 *
 * Design › Run and stage detection: key (change, stage); first sight opens
 * the root span `factory-stage:<change>:<stage>` with a deterministic
 * traceId from createTraceId("galaxy-factory:<change>:<stage>"); subagent
 * agent observations named by handoff role (#2/#3 suffixes for repeat
 * dispatches); tool and generation observations nested under them;
 * truncateForObservation 8000-char cap (GALAXY_FACTORY_TRACING_MAX_OBSERVATION_CHARS)
 * on every observation input/output before masking (TM-LF-02).
 *
 * Skeleton: implemented in group 3 (task 3.4).
 */

export const DEFAULT_MAX_OBSERVATION_CHARS = 8000;

export function maxObservationChars(): number {
  const raw = process.env.GALAXY_FACTORY_TRACING_MAX_OBSERVATION_CHARS;
  const parsed = raw ? Number.parseInt(raw, 10) : Number.NaN;
  return Number.isFinite(parsed) && parsed > 0 ? parsed : DEFAULT_MAX_OBSERVATION_CHARS;
}

/** Head-kept truncation with a marker; applied BEFORE masking. */
export function truncateForObservation(value: string, maxChars: number = maxObservationChars()): string {
  if (value.length <= maxChars) return value;
  const dropped = value.length - maxChars;
  return `${value.slice(0, maxChars)}…[truncated ${dropped} chars]…`;
}
