# galaxy-factory-tracing (skeleton)

Local opencode plugin that emits Langfuse traces for factory runs
(change `add-langfuse-observability`, ADR-0017). Auto-discovered from
`.opencode/plugins/` — no `opencode.jsonc` entry needed.

**Status: task 1.2 scaffold.** Modules `credentials.ts`, `masking.ts`,
`handoff.ts`, `runs.ts` and the `index.ts` wiring are implemented by
group 3 (tasks 3.1–3.5). Install, disable switches and verification steps
are documented in the full README that lands with task 3.5.

## Commands

```sh
npm install   # once, in this directory
npm test      # vitest run
npm run typecheck   # tsc --noEmit
```
