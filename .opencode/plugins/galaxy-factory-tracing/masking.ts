/**
 * Secret masking for exported observations (task 3.2).
 *
 * Design › Factory plugin › Secrets / Mask error behavior. The `mask`
 * callback handed to `LangfuseSpanProcessor` applies MASK_PATTERNS (the
 * shared contract, mirrored verbatim from the Python list in
 * packages/agent-tracing masking.py — patterns 1–10 incl. the TM-LF-02
 * extensions) to every covered attribute the SDK passes over.
 *
 * Build-time SDK re-verification (2026-12-07, task 3.2 obligation —
 * `npm pack @langfuse/otel@6.2.0`, shipped source read, not memory):
 * `LangfuseSpanProcessor.onEnd` → `applyMaskInPlace` runs the mask per
 * covered attribute inside `applyMask`, which **catches a throwing mask and
 * replaces that attribute with the literal sentinel
 * `<fully masked due to failed mask function>`** — the original value is
 * never exported (per-attribute fail-closed; the span still exports). The
 * covered attributes are exactly `langfuse.observation.input`,
 * `langfuse.trace.input`, `langfuse.observation.output`,
 * `langfuse.trace.output`, `langfuse.trace.metadata` and
 * `langfuse.observation.metadata.*` (each key, passed **decoded** — a
 * string, number or object, not the JSON encoding). Trace metadata
 * propagated with `propagateAttributes` is NOT masked (SDK d.ts), so
 * runs.ts keeps secret-derived content out of every attribute except
 * observation input/output/metadata (design › Mask error behavior (3)).
 *
 * The plugin mask wrapper below is the belt: it applies MASK_PATTERNS to
 * the data and, on any internal error, catches and returns the same
 * sentinel — never the input, never re-raised into the SDK's catch
 * (suspenders). It is EXCLUDED from the blanket hook try/catch fail-open
 * rule (TM-LF-01, fail-closed): it is the one path where swallowing an
 * error could export unmasked data.
 *
 * `[secret:NAME]` placeholders pass through unmasked. Unlike the Python
 * side (which passes through a placeholder only when it is the WHOLE
 * attribute value), this wrapper protects placeholders embedded anywhere in
 * a value, so the spec's placeholder form survives into the trace even
 * inside tool input/output JSON (the pattern-5 keyword rule would otherwise
 * redact an embedded `[secret:LONG_NAME]`).
 */

/**
 * The sentinel the @langfuse/otel SDK substitutes when a mask fails
 * (verified in shipped 6.2.0 source). The plugin wrapper returns the same
 * literal on its own internal error, so the behavior is deterministic and
 * does not depend on the SDK catch semantics alone.
 */
export const MASK_ERROR_SENTINEL = "<fully masked due to failed mask function>";

export interface MaskPattern {
  readonly pattern: RegExp;
  readonly replacement: string;
  /**
   * Skip this pattern for strings containing this substring. Pattern 8
   * (bare 40-char token) is skipped for `://` strings — connection strings
   * are handled by pattern 6 (same narrowing as py-common TM-03).
   */
  readonly skipWhenContains?: string;
}

/**
 * The shared masking pattern list (design › Masking), applied in order.
 * Mirrored verbatim from the Python list (packages/agent-tracing
 * masking.py); JS syntax equivalents (the `i` flag replaces Python's inline
 * `(?i)`). Patterns 9–10 (PII) are applied unconditionally here — the
 * plugin has no mask_pii knob in the design (the Python side gates them
 * behind mask_pii, default true, so the effective behavior matches).
 */
export const MASK_PATTERNS: readonly MaskPattern[] = [
  // 1. Langfuse public key.
  { pattern: /pk-lf-[A-Za-z0-9-]{8,}/g, replacement: "[REDACTED LANGFUSE PUBLIC KEY]" },
  // 2. Langfuse secret key.
  { pattern: /sk-lf-[A-Za-z0-9-]{8,}/g, replacement: "[REDACTED LANGFUSE SECRET KEY]" },
  // 3. AWS access key id.
  { pattern: /(AKIA|ASIA)[0-9A-Z]{16}/g, replacement: "[REDACTED AWS ACCESS KEY ID]" },
  // 4. Bearer token.
  { pattern: /Bearer\s+[A-Za-z0-9\-._~+/]{16,}={0,2}/g, replacement: "Bearer [REDACTED]" },
  // 5. Keyword-embedded key=value secrets (TM-LF-02 extension): the keyword
  //    may carry word characters before and after it, so "SecretString": "…",
  //    AWS_SECRET_ACCESS_KEY=… and client_secret: … all match. The key is
  //    kept (group 1), the value replaced.
  {
    pattern:
      /([\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|client[_-]?secret|access[_-]?key|credential|private[_-]?key)[\w.-]*["']?\s*[:=]\s*["']?)[^\s"',}]{6,}/gi,
    replacement: "$1[REDACTED]",
  },
  // 6. Connection-string credentials (TM-LF-02 extension): redact the
  //    password in scheme://user:pass@host (postgres, mysql, amqp, https, …).
  {
    pattern: /([a-z][a-z0-9+.-]*:\/\/[^/\s:@]+:)[^@\s/]+(@)/gi,
    replacement: "$1[REDACTED]$2",
  },
  // 7. PEM private-key block (TM-LF-02 extension).
  {
    pattern: /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----/g,
    replacement: "[REDACTED PRIVATE KEY]",
  },
  // 8. Bare 40-char base64-alphabet token (AWS secret access key shape),
  //    skipped for strings containing "://" (same narrowing as py-common
  //    TM-03; connection strings are handled by pattern 6).
  {
    pattern: /(?<![A-Za-z0-9/+=])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])/g,
    replacement: "[REDACTED]",
    skipWhenContains: "://",
  },
  // 9. Email (PII).
  { pattern: /\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g, replacement: "[REDACTED EMAIL]" },
  // 10. Phone (PII; the shape from the Langfuse masking docs).
  { pattern: /\b\d{3}[-. ]?\d{3}[-. ]?\d{4}\b/g, replacement: "[REDACTED PHONE]" },
];

/** `[secret:NAME]` placeholder form (shared contract placeholder convention). */
const PLACEHOLDER_RE = /\[secret:[A-Za-z0-9_.-]+\]/g;

/** Inert token standing in for a placeholder while patterns run. */
function placeholderToken(index: number): string {
  return `\u0000${index}\u0000`;
}

function protectPlaceholders(data: string): { text: string; placeholders: string[] } {
  const placeholders: string[] = [];
  const text = data.replace(PLACEHOLDER_RE, (match) => {
    placeholders.push(match);
    return placeholderToken(placeholders.length - 1);
  });
  return { text, placeholders };
}

function restorePlaceholders(text: string, placeholders: readonly string[]): string {
  return text.replace(/\u0000(\d+)\u0000/g, (_match, index: string) => placeholders[Number(index)] ?? "");
}

/** Apply MASK_PATTERNS in order to one string (mirrors the Python mask_text). */
function applyPatterns(data: string): string {
  let out = data;
  for (const { pattern, replacement, skipWhenContains } of MASK_PATTERNS) {
    if (skipWhenContains !== undefined && out.includes(skipWhenContains)) continue;
    out = out.replace(pattern, replacement);
  }
  return out;
}

export interface MaskOptions {
  /**
   * Test seam (TM-LF-01 verify): replace the pattern applier to inject a
   * fault. Production never sets this — MASK_PATTERNS is the applier.
   */
  readonly apply?: (data: string) => string;
}

function maskValue(value: unknown, options: MaskOptions): unknown {
  const apply = options.apply ?? applyPatterns;
  if (typeof value === "string") {
    const { text, placeholders } = protectPlaceholders(value);
    return restorePlaceholders(apply(text), placeholders);
  }
  // Observation metadata arrives decoded (verified in shipped 6.2.0
  // source): mask string values recursively so a nested secret cannot
  // survive; numbers/booleans/null carry no string-shaped secret.
  if (Array.isArray(value)) {
    return value.map((item) => maskValue(item, options));
  }
  if (value !== null && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
      out[key] = maskValue(item, options);
    }
    return out;
  }
  return value;
}

/**
 * The plugin mask wrapper (fail-closed, TM-LF-01).
 *
 * Applies MASK_PATTERNS to the data the SDK hands over (a string for
 * input/output/trace-metadata attributes; a decoded value for observation
 * metadata). On any internal error it catches and returns
 * MASK_ERROR_SENTINEL — never the input, never re-raised into the SDK's
 * catch. This callback is excluded from the blanket hook try/catch
 * fail-open rule.
 */
export function mask(data: unknown, options: MaskOptions = {}): unknown {
  try {
    return maskValue(data, options);
  } catch {
    return MASK_ERROR_SENTINEL;
  }
}
