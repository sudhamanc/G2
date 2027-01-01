/**
 * Everything that needs an installed package, in one module, so that a
 * worktree can load it from the main checkout (install.ts).
 */
export { LangfuseSpanProcessor } from "@langfuse/otel";
export { createTraceId, setLangfuseTracerProvider, startObservation } from "@langfuse/tracing";
import { tracing } from "@opentelemetry/sdk-node";

export const BasicTracerProvider = tracing.BasicTracerProvider;

export { resolveCredentials } from "./credentials.ts";
