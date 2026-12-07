/**
 * Secret masking for exported observations (task 3.2).
 *
 * Design › Factory plugin › Secrets / Mask error behavior: MASK_PATTERNS
 * mirrored verbatim from the Python list (packages/agent-tracing
 * masking.py, patterns 1-10 incl. the TM-LF-02 extensions). The mask
 * wrapper applies the patterns to the `data` string handed over by
 * LangfuseSpanProcessor; on any internal error it catches and returns the
 * sentinel below — never the input, never re-raised into the SDK's catch.
 * It is EXCLUDED from the blanket hook try/catch fail-open rule
 * (TM-LF-01, fail-closed).
 *
 * Skeleton: implemented in group 3 (task 3.2).
 */

/** The sentinel the @langfuse/otel SDK substitutes when a mask fails. */
export const MASK_ERROR_SENTINEL = "<fully masked due to failed mask function>";

/**
 * Mask one attribute value (stringified JSON from the SDK).
 * Fail-closed: internal error → MASK_ERROR_SENTINEL, never the input.
 */
export function mask(data: string): string {
  // Skeleton: passthrough until task 3.2 lands (patterns not yet applied).
  return data;
}
