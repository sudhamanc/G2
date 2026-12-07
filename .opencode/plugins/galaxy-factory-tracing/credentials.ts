/**
 * Langfuse credential resolution from AWS Secrets Manager (task 3.1).
 *
 * Design › Factory plugin › Credential resolution: SecretsManagerClient
 * (region us-east-2, requestTimeout 5000, maxAttempts 1) on the default
 * credential chain (the developer's aws-toolkit profile). Secret
 * `galaxy/langfuse`, JSON {publicKey, secretKey, baseUrl}; all three
 * fields required, pk-lf-/sk-lf- prefixes, https scheme, and hostname pin
 * against ALLOWED_HOSTS (TM-LF-03 — overridable only as an optional
 * parameter, never an env var). Credentials are held in memory only,
 * never logged or written to disk. Any failure → one WARNING (no values)
 * + null (tracing disabled); never raises; the factory is unaffected.
 *
 * Skeleton: implemented in group 3 (task 3.1).
 */

export interface LangfuseCredentials {
  publicKey: string;
  secretKey: string;
  baseUrl: string;
}

/** TM-LF-03 host pin. Test seam: optional parameter, never an env var. */
export const ALLOWED_HOSTS: readonly string[] = ["us.cloud.langfuse.com"];

export const SECRET_ID = "galaxy/langfuse";

export async function resolveCredentials(
  _options?: { allowedHosts?: readonly string[]; client?: unknown },
): Promise<LangfuseCredentials | null> {
  // Skeleton: returns null (tracing disabled) until task 3.1 lands.
  return null;
}
