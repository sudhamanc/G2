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

Install once, in the main checkout. A worktree has no `node_modules`, so the
plugin loads them from the main checkout there. All checkouts open in one OpenCode
server share one exporter.

Each checkout records whether tracing is on in `.factory/state/tracing.json`. The
dashboard (`node scripts/factory-dashboard.mjs`) shows a warning with the reason
while tracing is off in any checkout.

The package is self-contained (its own `package.json` and lockfile, outside
the repo's npm workspaces). `@opencode/plugin` is pinned exactly (2.4.5 —
matches the installed opencode); every Langfuse/OTel import is dynamic.

## Credentials (developer-profile secret read)

Resolved at plugin start from AWS Secrets Manager secret `galaxy/langfuse`
(JSON `{publicKey, secretKey, baseUrl}`) using the client-scoped `aws-toolkit`
profile even when the OpenCode service has no `AWS_PROFILE` environment
variable. **No IAM change is needed**: the human already has
`aws-toolkit` access; the plugin only reads the secret. Credentials are held
in memory only — never logged, never written to disk, never traced. The
`baseUrl` hostname is pinned to `us.cloud.langfuse.com` (TM-LF-03; the pin is
a module constant, overridable only as a test parameter, never an env var).
If the secret cannot be resolved, the plugin logs one value-free WARNING and
disables itself; the factory runs normally.

## Disable

Checked in this order:

1. `GALAXY_FACTORY_TRACING_DISABLED=1` (env — checked first, before any
   credential work).
2. Plugin option `enabled: false` (object form in `opencode.jsonc`).
3. opencode plugin control: `-galaxy-factory-tracing` in a configured
   `plugins` array.

When disabled the plugin loads, logs nothing, and emits nothing.

Other env knobs (non-secret): `GALAXY_FACTORY_TRACING_ENV` (`dev` default,
`demo` for demo deployments → `environment=` tag) and
`GALAXY_FACTORY_TRACING_MAX_OBSERVATION_CHARS` (observation input/output
truncation cap, default 8000 chars — bounds export cost and the
secret-exposure surface before masking runs).

## Masking (shared pattern list)

The plugin's `mask` callback applies the **same 10-pattern list** as the
Python foundation — the single shared artifact documented in
[`packages/agent-tracing/README.md`](../../../packages/agent-tracing/README.md#masking--the-shared-pattern-list-single-artifact)
and mirrored verbatim in `masking.ts`. `[secret:NAME]` placeholders pass
through (the plugin protects placeholders embedded anywhere in a value, so
the spec's placeholder form survives inside tool input/output JSON).

**Fail-closed (TM-LF-01):** the mask callback is the **sole exception** to
the fail-open rule below. On an internal mask error it returns the sentinel
`<fully masked due to failed mask function>` — never the input, never
re-raised into the SDK's catch (verified against the shipped `@langfuse/otel`
6.2.0 source: the SDK's own per-attribute catch substitutes the same
sentinel as a backstop). Secret-derived content is kept out of every
attribute except observation input/output/metadata (span names and custom
attributes like `change`/`stage` are non-secret identifiers by design).

## Fail-open contract

A broken plugin directory can never break opencode startup. Every
Langfuse/OTel/AWS import is dynamic inside `setup` under try/catch; missing
dependencies or init failure degrade to a warning + self-disable. Every hook
body and event handler is wrapped in try/catch — **except the mask callback**
(above), which is fail-closed. Export runs through the OTel batch processor
(async, non-blocking); export failures are logged locally with the
`[galaxy-factory-tracing]` prefix and never surface as a factory or stage
failure.

## Verify

```sh
# 1. Plugin loads and (with no resolvable secret) self-disables, opencode unaffected:
opencode run --standalone --print-logs "Reply with exactly: OK" 2>&1 | grep galaxy-factory-tracing

# 2. Disabled run emits nothing and does no credential work:
GALAXY_FACTORY_TRACING_DISABLED=1 opencode run --standalone --print-logs "Reply with exactly: OK" 2>&1 | grep galaxy-factory-tracing

# 3. Unit suite + type check:
npm test && npm run typecheck

# 4. Happy path (needs the galaxy/langfuse secret + a valid aws-toolkit login):
#    run any factory dispatch, then confirm in the Langfuse project a trace
#    tagged source=factory / change=<id> / stage=<stage> appears with the
#    subagent role as a distinctly named agent observation.
```

## Links

- Spec: `openspec/changes/archive/2026-12-11-add-langfuse-observability/specs/factory-observability/spec.md`
- Design: `openspec/changes/archive/2026-12-11-add-langfuse-observability/design.md` (§ Factory
  plugin, § Secrets Manager secret)
- ADRs: 0016, 0017
- Python foundation README:
  [`packages/agent-tracing/README.md`](../../../packages/agent-tracing/README.md)
- Demo: [`docs/demo/add-langfuse-observability.md`](../../../docs/demo/add-langfuse-observability.md)
