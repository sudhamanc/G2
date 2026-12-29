/**
 * Everything that needs an installed package, in one module, so that a
 * worktree can load it from the main checkout (install.ts).
 */
export { LangfuseSpanProcessor } from "@langfuse/otel";
export { createTraceId, startObservation } from "@langfuse/tracing";
export { NodeSDK } from "@opentelemetry/sdk-node";

export { resolveCredentials } from "./credentials.ts";
