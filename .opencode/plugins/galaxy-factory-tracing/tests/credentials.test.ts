import { describe, expect, it, vi } from "vitest";

import {
  ALLOWED_HOSTS,
  resolveCredentials,
  type SecretsManagerClientLike,
} from "../credentials";

const VALID = {
  publicKey: "pk-lf-abc12345def678",
  secretKey: "sk-lf-xyz98765uvw432",
  baseUrl: "https://us.cloud.langfuse.com",
};

function stubClient(secretString: string | undefined, error?: Error): SecretsManagerClientLike {
  return {
    send: async () => {
      if (error) throw error;
      return { SecretString: secretString };
    },
  };
}

function captureWarnings(): { lines: string[]; restore: () => void } {
  const lines: string[] = [];
  const original = console.error;
  vi.spyOn(console, "error").mockImplementation((line: string) => {
    lines.push(line);
  });
  return {
    lines,
    restore: () => {
      vi.restoreAllMocks();
      console.error = original;
    },
  };
}

describe("resolveCredentials", () => {
  it("resolves valid credentials (success scenario)", async () => {
    const creds = await resolveCredentials({ client: stubClient(JSON.stringify(VALID)) });
    expect(creds).toEqual(VALID);
  });

  it("pins the default allowed hosts to the US cloud endpoint (TM-LF-03)", () => {
    expect(ALLOWED_HOSTS).toEqual(["us.cloud.langfuse.com"]);
  });

  it("missing secret (ResourceNotFoundException) → null + one value-free WARNING", async () => {
    const log = captureWarnings();
    try {
      const notFound = new Error("Secret not found");
      notFound.name = "ResourceNotFoundException";
      const creds = await resolveCredentials({ client: stubClient(undefined, notFound) });
      expect(creds).toBeNull();
      const warnings = log.lines.filter((l) => l.includes("WARNING"));
      expect(warnings).toHaveLength(1);
      expect(warnings[0]).toContain("ResourceNotFoundException");
      expect(warnings[0]).not.toContain(VALID.secretKey);
    } finally {
      log.restore();
    }
  });

  it("denied access (AccessDeniedException) → null + one WARNING", async () => {
    const log = captureWarnings();
    try {
      const denied = new Error("AccessDenied");
      denied.name = "AccessDeniedException";
      const creds = await resolveCredentials({ client: stubClient(undefined, denied) });
      expect(creds).toBeNull();
      expect(log.lines.filter((l) => l.includes("WARNING"))).toHaveLength(1);
    } finally {
      log.restore();
    }
  });

  it("malformed JSON → null + one WARNING", async () => {
    const log = captureWarnings();
    try {
      const creds = await resolveCredentials({ client: stubClient("{not json") });
      expect(creds).toBeNull();
      expect(log.lines.filter((l) => l.includes("malformed JSON"))).toHaveLength(1);
    } finally {
      log.restore();
    }
  });

  it("missing SecretString → null + one WARNING", async () => {
    const log = captureWarnings();
    try {
      const creds = await resolveCredentials({ client: stubClient(undefined) });
      expect(creds).toBeNull();
      expect(log.lines.filter((l) => l.includes("WARNING"))).toHaveLength(1);
    } finally {
      log.restore();
    }
  });

  it("non-https baseUrl → null + one WARNING", async () => {
    const log = captureWarnings();
    try {
      const creds = await resolveCredentials({
        client: stubClient(JSON.stringify({ ...VALID, baseUrl: "http://us.cloud.langfuse.com" })),
      });
      expect(creds).toBeNull();
      expect(log.lines.filter((l) => l.includes("not https"))).toHaveLength(1);
    } finally {
      log.restore();
    }
  });

  it("disallowed host → disabled (TM-LF-03 host pin)", async () => {
    const log = captureWarnings();
    try {
      const creds = await resolveCredentials({
        client: stubClient(JSON.stringify({ ...VALID, baseUrl: "https://evil.example.com" })),
      });
      expect(creds).toBeNull();
      expect(log.lines.filter((l) => l.includes("allowed hosts"))).toHaveLength(1);
    } finally {
      log.restore();
    }
  });

  it("wrong key prefixes → null", async () => {
    const log = captureWarnings();
    try {
      const creds = await resolveCredentials({
        client: stubClient(JSON.stringify({ ...VALID, publicKey: "wrong-prefix" })),
      });
      expect(creds).toBeNull();
      expect(log.lines.filter((l) => l.includes("pk-lf-"))).toHaveLength(1);
    } finally {
      log.restore();
    }
  });

  it("missing field → null", async () => {
    const log = captureWarnings();
    try {
      const creds = await resolveCredentials({
        client: stubClient(JSON.stringify({ publicKey: VALID.publicKey, secretKey: VALID.secretKey })),
      });
      expect(creds).toBeNull();
      expect(log.lines.filter((l) => l.includes("missing or non-string"))).toHaveLength(1);
    } finally {
      log.restore();
    }
  });

  it("allowedHosts seam accepts an override (test-only, never env)", async () => {
    const creds = await resolveCredentials({
      allowedHosts: ["unreachable.invalid"],
      client: stubClient(JSON.stringify({ ...VALID, baseUrl: "https://unreachable.invalid" })),
    });
    expect(creds).not.toBeNull();
    expect(creds?.baseUrl).toBe("https://unreachable.invalid");
  });

  it("never raises: a non-Error throw still yields null + one WARNING", async () => {
    const log = captureWarnings();
    try {
      const creds = await resolveCredentials({
        client: {
          send: async () => {
            throw "string failure";
          },
        },
      });
      expect(creds).toBeNull();
      expect(log.lines.filter((l) => l.includes("WARNING"))).toHaveLength(1);
    } finally {
      log.restore();
    }
  });

  it("never logs credential values on success", async () => {
    const log = captureWarnings();
    try {
      await resolveCredentials({ client: stubClient(JSON.stringify(VALID)) });
      const joined = log.lines.join("\n");
      expect(joined).not.toContain(VALID.secretKey);
      expect(joined).not.toContain(VALID.publicKey);
    } finally {
      log.restore();
    }
  });
});
