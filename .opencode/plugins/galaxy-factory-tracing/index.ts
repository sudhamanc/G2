/**
 * galaxy-factory-tracing — opencode plugin entry point.
 *
 * Emits Langfuse traces for factory runs: one tagged trace per
 * (change, stage) segment, subagent agent observations named by handoff
 * role, tool and model-call observations nested under them.
 *
 * Fail-open contract (design › Factory plugin): a broken plugin directory
 * can never break opencode startup. All Langfuse/OTel imports are dynamic
 * inside `setup` under try/catch; missing dependencies or init failure
 * degrade to a warning + self-disable. The mask callback is the sole
 * fail-closed exception (see masking.ts).
 *
 * Skeleton (task 1.2): loads, logs, and registers no hooks yet. The full
 * wiring lands with group 3 (tasks 3.1-3.5).
 */
import { Plugin } from "@opencode/plugin";

import { logInfo, logWarn } from "./log";

export default Plugin.define({
  id: "galaxy-factory-tracing",
  setup(ctx) {
    // Disable precedence (design › Disable): env switch checked first.
    if (process.env.GALAXY_FACTORY_TRACING_DISABLED === "1") {
      logInfo("disabled via GALAXY_FACTORY_TRACING_DISABLED=1; emitting nothing");
      return () => {};
    }
    if (ctx.options.enabled === false) {
      logInfo("disabled via plugin option enabled=false; emitting nothing");
      return () => {};
    }
    logInfo(`plugin loaded (skeleton; opencode ${ctx.app.version}) — tracing wiring lands in group 3`);
    logWarn("skeleton loaded: no hooks registered, no traces emitted");
    return () => {
      logInfo("plugin unloaded");
    };
  },
});
