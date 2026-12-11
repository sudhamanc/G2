/**
 * Langfuse credential resolution from AWS Secrets Manager (task 3.1).
 *
 * Design › Factory plugin › Credential resolution: SecretsManagerClient
 * (region us-east-2, requestTimeout 5000 ms, maxAttempts 1) on the default
 * credential chain — the developer's `aws-toolkit` profile per the machine
 * convention (AWS_PROFILE or ~/.aws/config). Secret `galaxy/langfuse`, JSON
 * {publicKey, secretKey, baseUrl}; all three fields required, pk-lf-/sk-lf-
 * prefixes, https scheme, and hostname pin against ALLOWED_HOSTS (TM-LF-03:
 * a compromised secret cannot redirect trace data to a plain-HTTP URL or to
 * an arbitrary HTTPS endpoint; the pin is overridable only as an optional
 * parameter — the test seam — never an env var).
 *
 * Credentials are held in memory only, never logged or written to disk.
 * Any failure (missing secret, access denied, timeout, malformed JSON,
 * non-HTTPS URL, disallowed host) → one WARNING (no values) + null; the
 * function never raises — tracing is disabled for the session and the
 * factory starts and runs normally (spec: Plugin credentials resolve at
 * startup from the secret store › Unresolvable credentials disable tracing).
 */

import { GetSecretValueCommand, SecretsManagerClient } from "@aws-sdk/client-secrets-manager";

import { logWarn } from "./log.ts";

export interface LangfuseCredentials {
  /** Must start with `pk-lf-`. */
  publicKey: string;
  /** Must start with `sk-lf-`. */
  secretKey: string;
  /** Must be https:// AND its hostname must be in the allowed hosts. */
  baseUrl: string;
}

/**
 * TM-LF-03 host pin: the US cloud endpoint the human provisioned.
 * Test seam: override via the optional parameter, never an env var
 * (an env knob would re-open the redirect hole).
 */
export const ALLOWED_HOSTS: readonly string[] = ["us.cloud.langfuse.com"];

export const SECRET_ID = "galaxy/langfuse";

const REGION = "us-east-2";
const REQUEST_TIMEOUT_MS = 5000;
const MAX_ATTEMPTS = 1;

/**
 * Minimal structural seam for the Secrets Manager client so tests can
 * inject a stub without AWS access (the Python side's `client` seam).
 */
export interface SecretsManagerClientLike {
  send(command: { input: { SecretId?: string } }): Promise<{ SecretString?: string }>;
}

export interface ResolveCredentialsOptions {
  /** TM-LF-03 test seam — never read from the environment. */
  allowedHosts?: readonly string[];
  /** Test seam — defaults to a real client on the default credential chain. */
  client?: SecretsManagerClientLike;
}

function defaultClient(): SecretsManagerClientLike {
  const client = new SecretsManagerClient({
    region: REGION,
    requestHandler: { requestTimeout: REQUEST_TIMEOUT_MS },
    maxAttempts: MAX_ATTEMPTS,
  });
  return {
    send: (command) =>
      client.send(new GetSecretValueCommand({ SecretId: command.input.SecretId })) as Promise<{
        SecretString?: string;
      }>,
  };
}

/**
 * Validate the parsed secret JSON. Returns the credentials or null; the
 * failure reason is logged as one value-free WARNING by the caller.
 */
function validate(
  parsed: unknown,
  allowedHosts: readonly string[],
): { credentials: LangfuseCredentials } | { failure: string } {
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    return { failure: "secret JSON is not an object" };
  }
  const record = parsed as Record<string, unknown>;
  const { publicKey, secretKey, baseUrl } = record;
  if (typeof publicKey !== "string" || typeof secretKey !== "string" || typeof baseUrl !== "string") {
    return { failure: "missing or non-string publicKey/secretKey/baseUrl field" };
  }
  if (!publicKey.startsWith("pk-lf-")) {
    return { failure: "publicKey does not carry the pk-lf- prefix" };
  }
  if (!secretKey.startsWith("sk-lf-")) {
    return { failure: "secretKey does not carry the sk-lf- prefix" };
  }
  let url: URL;
  try {
    url = new URL(baseUrl);
  } catch {
    return { failure: "baseUrl is not a valid URL" };
  }
  if (url.protocol !== "https:") {
    return { failure: "baseUrl is not https" };
  }
  const hostname = url.hostname.toLowerCase();
  if (!allowedHosts.includes(hostname)) {
    return { failure: "baseUrl hostname is not in the allowed hosts (TM-LF-03 host pin)" };
  }
  return {
    credentials: { publicKey, secretKey, baseUrl },
  };
}

/**
 * Resolve the Langfuse credentials from Secrets Manager.
 *
 * Never raises: any failure logs one WARNING (no values) and returns null
 * (tracing disabled, factory unaffected).
 */
export async function resolveCredentials(
  options: ResolveCredentialsOptions = {},
): Promise<LangfuseCredentials | null> {
  const allowedHosts = options.allowedHosts ?? ALLOWED_HOSTS;
  const client = options.client ?? defaultClient();
  try {
    const response = await client.send(new GetSecretValueCommand({ SecretId: SECRET_ID }));
    const secretString = response.SecretString;
    if (secretString === undefined) {
      logWarn(`credential resolution failed for ${SECRET_ID}: secret has no SecretString; tracing disabled`);
      return null;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(secretString);
    } catch {
      logWarn(`credential resolution failed for ${SECRET_ID}: malformed JSON; tracing disabled`);
      return null;
    }
    const result = validate(parsed, allowedHosts);
    if ("failure" in result) {
      logWarn(`credential resolution failed for ${SECRET_ID}: ${result.failure}; tracing disabled`);
      return null;
    }
    return result.credentials;
  } catch (error) {
    // Never log values: only the error name (e.g. ResourceNotFoundException,
    // AccessDeniedException) — AWS error messages carry no secret values,
    // but we keep the surface minimal regardless.
    const name = error instanceof Error ? error.name : typeof error;
    logWarn(`credential resolution failed for ${SECRET_ID}: ${name}; tracing disabled`);
    return null;
  }
}
