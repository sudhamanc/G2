import { describe, expect, it } from "vitest";

import { mask, MASK_ERROR_SENTINEL, MASK_PATTERNS } from "../masking";

describe("MASK_PATTERNS (shared contract, design › Masking)", () => {
  it("mirrors the Python list: 10 patterns in order", () => {
    expect(MASK_PATTERNS).toHaveLength(10);
  });

  it("pattern 1: Langfuse public key", () => {
    expect(mask("key pk-lf-abc12345def678 here")).toBe("key [REDACTED LANGFUSE PUBLIC KEY] here");
  });

  it("pattern 2: Langfuse secret key", () => {
    expect(mask("key sk-lf-xyz98765uvw432 here")).toBe("key [REDACTED LANGFUSE SECRET KEY] here");
  });

  it("pattern 3: AWS access key id", () => {
    expect(mask("id AKIAIOSFODNN7EXAMPLE end")).toBe("id [REDACTED AWS ACCESS KEY ID] end");
    expect(mask("id ASIAIOSFODNN7EXAMPLE end")).toBe("id [REDACTED AWS ACCESS KEY ID] end");
  });

  it("pattern 4: bearer token", () => {
    expect(mask("Authorization: Bearer abcdefghijklmnop1234")).toBe(
      "Authorization: Bearer [REDACTED]",
    );
  });

  it("pattern 5: keyword-embedded key=value secrets (TM-LF-02 extension)", () => {
    // "SecretString": "…" — the AWS Secrets Manager JSON shape.
    expect(mask('{"SecretString": "abc123def456ghi"}')).toBe('{"SecretString": "[REDACTED]"}');
    // AWS_SECRET_ACCESS_KEY=… — keyword carries word chars before it.
    expect(mask("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI")).toBe("AWS_SECRET_ACCESS_KEY=[REDACTED]");
    // client_secret: … — keyword carries a separator inside it.
    expect(mask("client_secret: ghp_16C7e42F292c6912E7710c838347A5667")).toBe(
      "client_secret: [REDACTED]",
    );
  });

  it("pattern 6: connection-string credentials (TM-LF-02 extension)", () => {
    expect(mask("postgres://user:secretpass@host:5432/db")).toBe(
      "postgres://user:[REDACTED]@host:5432/db",
    );
    expect(mask("amqp://admin:hunter2@example.com/vh")).toBe(
      "amqp://admin:[REDACTED]@example.com/vh",
    );
  });

  it("pattern 7: PEM private-key block (TM-LF-02 extension)", () => {
    const pem =
      "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj\n-----END PRIVATE KEY-----";
    expect(mask(pem)).toBe("[REDACTED PRIVATE KEY]");
  });

  it("pattern 8: bare 40-char base64-alphabet token", () => {
    const token = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"; // 40 chars
    expect(token).toHaveLength(40);
    expect(mask(`token ${token} end`)).toBe("token [REDACTED] end");
  });

  it("pattern 8 is skipped for strings containing :// (py-common TM-03 narrowing)", () => {
    const token = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY";
    const url = `https://example.com/path/${token}`;
    // No user:pass@ shape, so pattern 6 does not fire; pattern 8 is skipped
    // because the string contains :// — the token survives (design narrowing).
    expect(mask(url)).toBe(url);
  });

  it("pattern 9: email (PII)", () => {
    expect(mask("contact john.doe@example.com now")).toBe("contact [REDACTED EMAIL] now");
  });

  it("pattern 10: phone (PII)", () => {
    expect(mask("call 555-123-4567 today")).toBe("call [REDACTED PHONE] today");
  });

  it("applies patterns in order without re-mangling redaction tokens", () => {
    // A sk-lf- key inside a JSON blob: pattern 2 redacts it, and pattern 5
    // must not re-match the resulting "[REDACTED LANGFUSE SECRET KEY]" token.
    const input = '{"key":"sk-lf-abc12345def","note":"ok"}';
    const out = mask(input);
    expect(out).toBe('{"key":"[REDACTED LANGFUSE SECRET KEY]","note":"ok"}');
  });
});

describe("mask error path (TM-LF-01, fail-closed)", () => {
  it("the sentinel is the exact @langfuse/otel 6.2.0 literal", () => {
    expect(MASK_ERROR_SENTINEL).toBe("<fully masked due to failed mask function>");
  });

  it("a throwing pattern application returns the sentinel, never the input", () => {
    const input = "super-secret-value";
    const result = mask(input, {
      apply: () => {
        throw new Error("injected mask fault");
      },
    });
    expect(result).toBe(MASK_ERROR_SENTINEL);
    expect(result).not.toBe(input);
    expect(String(result)).not.toContain("super-secret-value");
  });

  it("a throwing pattern application on an object returns the sentinel", () => {
    const result = mask({ nested: { token: "abc" } }, {
      apply: () => {
        throw new Error("injected mask fault");
      },
    });
    expect(result).toBe(MASK_ERROR_SENTINEL);
  });

  it("the wrapper does not re-raise into the SDK catch", () => {
    // mask() must return (not throw) even when the applier throws, so the
    // SDK's own per-attribute catch is a backstop, not the only guard.
    expect(() =>
      mask("x", {
        apply: () => {
          throw new Error("fault");
        },
      }),
    ).not.toThrow();
  });
});

describe("placeholder passthrough (shared contract)", () => {
  it("[secret:NAME] survives masking intact", () => {
    const input = '{"output":"[secret:LANGFUSE_SECRET_KEY]","status":"ok"}';
    expect(mask(input)).toBe(input);
  });

  it("protects an embedded placeholder inside tool output JSON (pattern 5 would otherwise redact it)", () => {
    // The opencode secret mechanism substitutes [secret:NAME] into tool
    // output; pattern 5 (keyword-secret) would redact an embedded
    // [secret:LONG_NAME], so the wrapper protects placeholders anywhere in
    // the value — the spec placeholder form survives into the trace.
    const input = String.raw`{"output":"credential fetched [secret:LANGFUSE_SECRET_KEY] ok"}`;
    expect(mask(input)).toBe(input);
  });

  it("a placeholder embedded next to a secret still redacts the secret", () => {
    const input = "[secret:AWS_KEY] AKIAIOSFODNN7EXAMPLE";
    expect(mask(input)).toBe("[secret:AWS_KEY] [REDACTED AWS ACCESS KEY ID]");
  });
});

describe("decoded observation metadata (shipped 6.2.0 behavior)", () => {
  it("masks string values inside an object recursively", () => {
    const input = { command: "aws secretsmanager get-secret-value", error: "AKIAIOSFODNN7EXAMPLE" };
    expect(mask(input)).toEqual({
      command: "aws secretsmanager get-secret-value",
      error: "[REDACTED AWS ACCESS KEY ID]",
    });
  });

  it("passes numbers and booleans through unchanged", () => {
    expect(mask(3)).toBe(3);
    expect(mask(true)).toBe(true);
    expect(mask(null)).toBeNull();
  });
});
