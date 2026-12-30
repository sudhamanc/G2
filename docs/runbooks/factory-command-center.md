# Galaxy Factory command center

Use Node 24.5+ (tested on Node 26) and a trusted local checkout. Follow the [Factory cutover](../factory.md#switch-an-existing-checkout) first. Run the shared dashboard from the coordinator checkout and open http://localhost:4711:

```bash
node scripts/factory-dashboard.mjs
# Galaxy 2.0 · Factory · http://localhost:4711
```

This is the single dashboard entry point. It starts the pinned dashboard, which estimates each session's cost at OpenRouter's list price for its model. Use it instead of `software-factory dashboard`: the script looks up the model of sub-agent sessions, matches the local `cmaclab` models by name and uses the input price where OpenRouter lists no cache price. Without it, most Galaxy sessions show **No price**. The prices are a reference, not an invoice. Its control ledger is the coordinator's ignored `.factory/state/` directory (`controls.sqlite`). Never start `npm run board:ui` or `scripts/board-ui.mjs` (whose ledger is `<gitdir>/factory-board`) alongside it. A dashboard started inside a feature worktree reads only that worktree's `.factory/state/` and shows no coordinator runner controls. If the port is occupied by another process, check its PID, working directory and command, then pass `--port 4791` to the dashboard command. Keep a single coordinator. The server binds to IPv4 loopback only (`127.0.0.1`). Do not proxy it. The person at the machine acts as `human`. Reload after the eight-hour page session expires. Drafts are in memory; copy unfinished text before reloading.

## Two-minute walkthrough

1. Home shows what is running, what needs you and how far each started feature is. Stale items fold away. Open **Intake routing and agreement** from Search (`/`). Compare History with Evidence: `deploy · devops-engineer · PASS` is a formal verdict, while the later factory thread m-1439 asks for a final test round — a request, not a completed test. A change whose newest record is that kind of final-test request, and which is not archived, shows **Verifying** with next action **Collect final test report**; the shared Factory's `Verification follows deployment` test pins the rule. Live evidence may have advanced: the final test PASS and archive PASS are now recorded, so the card shows Archived. **Traces** lists the tagged factory traces the shared reader returns for the change's stages.
2. Follow Dependencies to the upstream change. From Plan open Timeline and Critical path, delay a predecessor, then change weekly capacity in Forecast. Dates are what-if weekdays, excluding unresolved work. Fix ambiguous references in the owning roadmap with exact change IDs. Explicit ranges include lettered rows. The outside-roadmap list explains why Features and roadmap totals differ.
3. In Threads pick a feature's channel, then a step. Check the worktree before replying. Identical copies can share a conversation; select the target copy. Divergent copies appear separately. A stale write needs a fresh review. Only the addressed human can acknowledge or fix, and only a human raiser can verify and close in the browser.
4. Open Agents for recent runner heartbeats, Costs for estimates by agent, feature and model, and Insights for observed performance and trace waterfalls. Choose a period and open a trace to see the contributing observations. Busy time is a union of observed intervals; not all factory runs emit agent spans. Missing telemetry is not proof of inactivity.

## Telemetry

The existing Galaxy plugin is the only trace producer. New segments add `project=galaxy-2-0` to the existing stage tags. Before the cutover, traces had no project tag. Inspect those in the existing Langfuse project or the legacy command center. The shared reader intentionally limits its query to the Galaxy tag. A missing historical trace in this view does not imply that a run was lost.

Install the existing [factory tracing plugin dependencies](../../.opencode/plugins/galaxy-factory-tracing/README.md). The server uses the `aws-toolkit` profile and the existing `galaxy/langfuse` secret in `us-east-2` when telemetry is requested. No browser keys. Langfuse US reads are filtered to `source=factory`, capped at eight pages of 500 observations, cached for one minute. Partial windows and missing prices are labeled. Check source tags, time window and local profile access if unavailable: when the `aws-toolkit` profile cannot resolve credentials, the trace endpoints answer 503 and the page says "Langfuse unavailable. Local evidence is still available." Renew with `aws login --profile aws-toolkit` and reload.

### Interpreting missing metrics

Home, Agents and Costs read the local OpenCode v2 service (`opencode` on PATH) independently of AWS. Project records must match the canonical Git repository path. Session counters cover the lifetime of sessions updated in the period. Select **Factory tree** to exclude other specialist work. The live indicator comes from OpenCode's active list, not the runner ledger. Observed time only covers each session's last busy interval. A change link means the session title matched a single known change ID.

Under **Costs → By model → Use my own prices**, enter USD prices per million tokens to replace OpenRouter's for that model. Leave every field empty to go back. Your prices stay in the browser. Estimates use the session's recorded model, not historical model switches. A reported zero is not a verified invoice.

The reader discovers tagged factory stages first and joins their descendants by parent ID within the same trace. Session usage recorded as metadata appears separately under **Costs**, in the Langfuse section. These snapshots can overlap. They are not per-call charges and a reported zero does not establish a provider bill. Only complete structured usage on generation and embedding observations is totaled. Historical executions can be visible even when no current runner is attached.

## Historical nested replies

The original board contains ten replies addressed to eight other replies. The pinned dashboard groups direct children under each root. Its warning about eight missing roots refers to these intermediate replies. All referenced files exist. Follow the links below for the complete conversation or use the project CLI with `board show <nested-reply-id>`. Keep the original message IDs and parent relationships intact.

| Original thread | Intermediate reply | Nested replies |
|---|---|---|
| [m-0343](../../.opencode/board/messages/m-0343.json) | [m-0344](../../.opencode/board/messages/m-0344.json) | [m-0386](../../.opencode/board/messages/m-0386.json) |
| [m-0345](../../.opencode/board/messages/m-0345.json) | [m-0348](../../.opencode/board/messages/m-0348.json) | [m-0387](../../.opencode/board/messages/m-0387.json) |
| [m-0349](../../.opencode/board/messages/m-0349.json) | [m-0353](../../.opencode/board/messages/m-0353.json) | [m-0392](../../.opencode/board/messages/m-0392.json) |
| [m-0400](../../.opencode/board/messages/m-0400.json) | [m-0406](../../.opencode/board/messages/m-0406.json) | [m-0423](../../.opencode/board/messages/m-0423.json) |
| [m-0403](../../.opencode/board/messages/m-0403.json) | [m-0407](../../.opencode/board/messages/m-0407.json) | [m-0424](../../.opencode/board/messages/m-0424.json) |
| [m-0522](../../.opencode/board/messages/m-0522.json) | [m-0529](../../.opencode/board/messages/m-0529.json) | [m-0444](../../.opencode/board/messages/m-0444.json) |
| [m-0570](../../.opencode/board/messages/m-0570.json) | [m-0572](../../.opencode/board/messages/m-0572.json) | [m-0573](../../.opencode/board/messages/m-0573.json) |
| [m-0395](../../.opencode/board/messages/m-0395.json) | [m-0980](../../.opencode/board/messages/m-0980.json) | [m-1029](../../.opencode/board/messages/m-1029.json), [m-1034](../../.opencode/board/messages/m-1034.json), [m-1037](../../.opencode/board/messages/m-1037.json) |

## Operator controls

Fresh sessions follow the [dispatch protocol](../../.opencode/agents/factory.md). Controls live in the coordinator's ignored `.factory/state/controls.sqlite`; evidence receipts live in each feature checkout's ignored `.factory/state/` directory. Run the dashboard from the coordinator so it reads that ledger. Leave the previous control store intact. Older sessions must drain before switching. Legacy control actions never authorize a fresh run.

Choose a run in Agents, confirm the target and action (the dialog names the change, stage and attempt), then check the operator log. A receipt moves `requested` → `acknowledged` → `dispatched`, or is `rejected`; while one is pending the run shows **Awaiting acknowledgement**. Pause takes effect at the next checkpoint; Resume releases that hold. A failed eligible test or review may offer Retry (test budget 3, review budget 2 from `.factory/config.json` `loops`). Never use this to repeat a deployment: a failed deploy run offers no Retry. A requested action is not a verdict. On a stale run or indeterminate receipt, check the request ID or the `<run>:<attempt>` dispatch reference against the factory session and status log before intervening. Do not delete a live ledger or start a replacement attempt to clear a hold.

## Feature director launch and recovery

Run one feature director per reserved feature worktree from the coordinator:

1. Reconcile the roadmap statuses and write scopes (`Writes` column) first. Run `node .factory/node_modules/software-factory/bin/software-factory.mjs dispatch <initiative> --check` and fix every problem. Claims are refused until it passes.
2. Run `node .factory/node_modules/software-factory/bin/software-factory.mjs launch <initiative>` in one terminal, or ask the `coordinator` agent to start them. It claims the ready features, starts a director for each on the saved factory model and supervises them. To open a single reserved feature, run `node .factory/node_modules/software-factory/bin/software-factory.mjs feature start <id>`. Do not launch feature directors by posting directly to `/api/session`: sessions created that way lack the interactive `permissions.mode: auto` used by `feature start`, so any permission prompt stalls the director forever and the feature appears running but never progresses.
3. Keep `node .factory/node_modules/software-factory/bin/software-factory.mjs supervise` running (`launch` starts it). It renews active runs, resumes idle directors and lists features that need an approval or an answer. Without it, after every dispatch start `node .factory/node_modules/software-factory/bin/software-factory.mjs gate watch <run>` in the background while the agent works. Renew the lease while the run is confirmed active; an assignment without a heartbeat shows as stale and does not count as an active runner.
4. Keep the shared dashboard on http://localhost:4711 (started with `node scripts/factory-dashboard.mjs` from the coordinator). Do not start `scripts/board-ui.mjs` alongside it. If an old archived session appears as Running or malformed history roles appear, verify the shared-factory pin includes the archived-state priority and run/session role-list fix, then restart the dashboard.

### Stalled or sleeping directors

A director can look idle or "running" without progressing when a tool call is stuck or when a background child completed but the parent ended its turn before recording the handoff. Recover as follows:

1. Inspect the director session's last message and tool state. A shell/write tool stuck in `running` is usually an unanswered permission prompt or hung command.
2. Check child sessions for the feature. If the child completed, the director may only need a continuation prompt; do not create a duplicate director or run.
3. Send a continuation prompt to the existing director session: "Continue the feature session from your current state: process any completed subagent result, resolve pending tool calls, record missing stage handoffs, and advance the pipeline. Do not wait for approval."
4. Because the fix is now pinned in the shared Factory, prefer a fresh interactive `feature start <id>` session when a director was created through the raw API and stalls on permissions. Never delete live runs or ledgers; reconcile with `gate checkpoint <run>` and record the report once accepted.

## Verification and rollback

Run `node --test --experimental-test-coverage tests/board/*.test.mjs` with the local Playwright Chromium headless shell installed on macOS, or set `CHROME_BIN` to the Chromium executable. Tests create a temporary repository, prove isolation and replay handling, and exercise a real browser and cooperating CLI without changing live messages.

Before replacing a listener check its PID, working directory and command. Test a candidate on a spare port first. To roll back, reconcile pending holds, stop only the owned process and restart the previously verified version from its original checkout. Preserve messages, logs and receipts. No CDK deployment is involved.
