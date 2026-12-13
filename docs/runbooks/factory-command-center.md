# Galaxy Factory command center

Use Node 24.5+ (tested on Node 26) and a trusted local checkout. Start `npm run board:ui` and open http://localhost:4711. For a second instance use `npm run board:ui -- --port 4791`. The server binds to IPv4 loopback only. Do not proxy it. The person at the machine acts as `human`. Reload after the eight-hour page session expires. Drafts are in memory; copy unfinished text before reloading.

## Two-minute walkthrough

1. Overview shows human requests, blockers and active work first. Open **Intake routing and agreement** from Search (`/`). Compare History with Evidence: deployment passed, but a later request for final tests is not a completed test. Live evidence may have advanced.
2. Follow Dependencies to the upstream change. From Project plan open Timeline and Critical path, delay a predecessor, then change weekly capacity in Forecast. Dates are what-if weekdays, excluding unresolved work. Fix ambiguous references in the owning roadmap with exact change IDs. Explicit ranges include lettered rows. The outside-roadmap list explains why Kanban and roadmap totals differ.
3. In Threads choose Open or Reviews. Check the worktree before replying. Identical copies can share a conversation; select the target copy. Divergent copies appear separately. A stale write needs a fresh review. Only the addressed human can acknowledge or fix, and only a human raiser can verify and close in the browser.
4. Open Agents for recent runner heartbeats, and Insights for observed performance, costs and trace waterfalls. Choose a period and open a trace to see the contributing observations. Busy time is a union of observed intervals; not all factory runs emit agent spans. Missing telemetry is not proof of inactivity.

## Telemetry

Install the existing [factory tracing plugin dependencies](../../.opencode/plugins/galaxy-factory-tracing/README.md). The server uses the `aws-toolkit` profile and the existing `galaxy/langfuse` secret in `us-east-2` when telemetry is requested. No browser keys. Langfuse US reads are filtered to `source=factory`, capped at eight pages of 500 observations, cached for one minute. Partial windows and missing prices are labeled. Check source tags, time window and local profile access if unavailable.

### Interpreting missing metrics

Agents and Tokens & cost read the local OpenCode v2 service (`opencode` on PATH) independently of AWS. Project records must match the canonical Git repository path. Session counters cover the lifetime of sessions updated in the period. Select **Factory tree** to exclude other specialist work. The live indicator comes from OpenCode's active list, not the runner ledger. Observed time only covers each session's last busy interval. A change link means the session title matched a single known change ID.

Under **By model**, enter incremental USD prices per million tokens, including explicit zeroes for included categories. Estimates use the session's recorded model, not historical model switches. Clear rates to remove an estimate. Rates stay in the browser. A reported zero is not a verified invoice.

The reader discovers tagged factory stages first and joins their descendants by parent ID within the same trace. Session usage recorded as metadata appears separately under **Insights → Tokens & cost**. These snapshots can overlap. They are not per-call charges and a reported zero does not establish a provider bill. Only complete structured usage on generation and embedding observations is totaled. Historical executions can be visible even when no current runner is attached.

## Operator controls

Only new participating factory sessions follow the [dispatch protocol](../../.opencode/agents/factory.md). Runner state lives under the current checkout's private Git directory in `factory-board/controls.sqlite`. Each checkout controls only its own participating runs. A recent heartbeat means the runner is reachable, not that any specific step has stopped.

Choose a run in Agents, confirm the target and action, then check the operator log. Pause takes effect at the next checkpoint; Resume releases that hold. A failed eligible test/review may offer Retry. Never use this to repeat a deployment. A requested action is not a verdict. On stale or indeterminate receipt check the dispatch ID against the factory session and status log before intervening. Do not delete a live ledger or start a replacement attempt to clear a hold.

## Verification and rollback

Run `node --test --experimental-test-coverage tests/board/*.test.mjs` with the local Playwright Chromium headless shell installed on macOS, or set `CHROME_BIN` to the Chromium executable. Tests create a temporary repository, prove isolation and replay handling, and exercise a real browser and cooperating CLI without changing live messages.

Before replacing a listener check its PID, working directory and command. Test a candidate on a spare port first. To roll back, reconcile pending holds, stop only the owned process and restart the previously verified version from its original checkout. Preserve messages, logs and receipts. No CDK deployment is involved.
