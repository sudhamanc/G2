/**
 * Local plugin log.
 *
 * Every line goes to `console.error` with the `[galaxy-factory-tracing]`
 * prefix so it lands in the opencode server log (design › Factory plugin ›
 * Fail-open). The plugin never logs credential values or secret material —
 * errors are reduced to name + message only.
 */

const PREFIX = "[galaxy-factory-tracing]";

export function logInfo(message: string): void {
  console.error(`${PREFIX} ${message}`);
}

export function logWarn(message: string): void {
  console.error(`${PREFIX} WARNING ${message}`);
}

export function logError(message: string, error?: unknown): void {
  const detail =
    error instanceof Error ? `${error.name}: ${error.message}` : error !== undefined ? String(error) : "";
  console.error(detail ? `${PREFIX} ERROR ${message} (${detail})` : `${PREFIX} ERROR ${message}`);
}
