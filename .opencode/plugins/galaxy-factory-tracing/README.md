# galaxy-factory-tracing

Local opencode plugin that emits [Langfuse](https://langfuse.com) traces for
software-factory runs (change `add-langfuse-observability`, ADR-0017). It is
auto-discovered from `.opencode/plugins/` — **no `opencode.jsonc` entry
needed**.

One trace per `(change, stage)` segment (`factory-stage:<change>:<stage>`,
deterministic trace id recomputable from a factory-log entry), tagged
`source=factory` / `change=` / `stage=` / `environment=`. Each dispatched
subagent is an `agent` observation named by its handoff `role:` (`#2`/`#3`
for repeat dispatches), with its tool calls and model calls nested under it.

## Install

```sh
cd .opencode/plugins/galaxy-factory-tracing
npm install        # once; creates node_modules + the committed lockfile
npm test           # vitest run
npm run typecheck  # tsc --noEmit
```

## Credentials

Resolved at plugin start from AWS Secrets Manager secret `galaxy/langfuse`
(JSON `{publicKey, secretKey, baseUrl}`) using the developer's default AWS
credential chain (the `aws-toolkit` profile). Credentials are held in memory
only — never logged, never written to disk. The `baseUrl` hostname is pinned
to `us.cloud.langfuse.com` (TM-LF-03). If the secret cannot be resolved, the
plugin logs one value-free WARNING and disables itself; the factory runs
normally.

## Disable

Checked in this order:

1. `GALAXY_FACTORY_TRACING_DISABLED=1` (env — checked first, before any
   credential work).
2. Plugin option `enabled: false` (object form in `opencode.jsonc`).
3. opencode plugin control: `-galaxy-factory-tracing` in a configured
   `plugins` array.

When disabled the plugin loads, logs nothing, and emits nothing.

## Fail-open contract

A broken plugin directory can never break opencode startup. Every
Langfuse/OTel/AWS import is dynamic inside `setup` under try/catch; missing
dependencies or init failure degrade to a warning + self-disable. Every hook
body and event handler is wrapped in try/catch — **except the mask callback**,
which is fail-closed (`masking.ts`): on an internal mask error it returns the
`<fully masked due to failed mask function>` sentinel, never the unmasked
input (TM-LF-01).

## Verify

```sh
# plugin loads and (with no resolvable secret) self-disables, opencode unaffected:
opencode run --standalone --print-logs "Reply with exactly: OK" 2>&1 | grep galaxy-factory-tracing
# disabled run emits nothing and does no credential work:
GALAXY_FACTORY_TRACING_DISABLED=1 opencode run --standalone --print-logs "Reply with exactly: OK" 2>&1 | grep galaxy-factory-tracing
```

> The full adoption/verification README (developer-profile secret read,
> self-audit, secret-scan gate) is written by the docs stage (task 6.1).
